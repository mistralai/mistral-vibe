//! `/hooks` keys and paste: the list's, the form's while it is open, or the deletion's confirmation.

use std::path::PathBuf;
use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseEvent};

use super::form::FormField;
use super::rows::{self, Row};
use super::{close, confirm, request, selectable, Change, Event, Form};
use crate::app::App;
use crate::chat_input::Action;
use crate::option_list::Click;
use crate::search_field::{self, Press};
use crate::selection::RegionId;
use crate::server::{method, Client};
use crate::utils::text::{first_line, multi_line};

pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    // A save or delete in flight settles the form or confirmation it came from first.
    if app.hooks.saving && (app.hooks.form.is_some() || app.hooks.confirm.is_some()) {
        return;
    }
    if app.hooks.confirm.is_some() {
        return confirm_key(app, client, key);
    }
    if app.hooks.form.is_some() {
        return form_key(app, client, key);
    }
    let state = &mut app.hooks;
    if search_field::handle_key(&mut state.filter, &key).handled(|| super::reset_highlight(app)) {
        return;
    }
    if key
        .modifiers
        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER)
    {
        return;
    }
    match key.code {
        KeyCode::Esc => close(app),
        KeyCode::Up | KeyCode::Char('k') => step(app, false),
        KeyCode::Down | KeyCode::Char('j') => step(app, true),
        KeyCode::PageUp => jump(app, -page(app)),
        KeyCode::PageDown => jump(app, page(app)),
        KeyCode::Home => jump(app, isize::MIN / 2),
        KeyCode::End => jump(app, isize::MAX / 2),
        KeyCode::Enter | KeyCode::Char('e') if !app.hooks.saving => edit(app),
        KeyCode::Char('n') if !app.hooks.saving => new(app),
        KeyCode::Char('x') if !app.hooks.saving => confirm::ask(app),
        KeyCode::Char('o') => open_file(app),
        _ => {}
    }
}

fn step(app: &mut App, down: bool) {
    let rows = rows::rows(&app.hooks);
    let selectable = |index: usize| rows[index].selectable();
    app.hooks.list.step(down, rows.len(), true, selectable);
}

/// Pages and Home/End move by hooks and clamp at the ends.
fn jump(app: &mut App, delta: isize) {
    let selectable = selectable(app);
    let Some(last) = selectable.len().checked_sub(1) else {
        return;
    };
    let current = app.hooks.list.selected();
    let position = selectable.iter().position(|index| *index == current);
    let target = (position.unwrap_or(0) as isize).saturating_add(delta);
    app.hooks
        .list
        .select(selectable[target.clamp(0, last as isize) as usize]);
}

fn page(app: &App) -> isize {
    app.hooks.list_area.height.max(1) as isize
}

/// Enter or `e`: the form on the highlighted hook, when its file is editable; on a problem, its file in the editor.
fn edit(app: &mut App) {
    let state = &app.hooks;
    let (file, hook) = match rows::rows(state).get(state.list.selected()).cloned() {
        Some(Row::Hook(file, hook)) => (file, hook),
        Some(Row::Problem(_)) => return open_file(app),
        _ => return,
    };
    let file_view = &state.hooks.files[file];
    if !file_view.editable {
        return;
    }
    let hook = &file_view.hooks[hook];
    let Some(form) = Form::editing(file, hook) else {
        let kind = &hook.kind;
        app.hooks.error = Some(format!(
            "This Vibe cannot edit {kind} hooks. Press o to edit the file."
        ));
        return;
    };
    app.hooks.error = None;
    app.hooks.form = Some(form);
}

/// `n`: an empty form, saving in the highlighted hook's file or the first editable one.
fn new(app: &mut App) {
    let Some(target) = rows::target_file(&app.hooks) else {
        return;
    };
    let form = Form::new(&app.hooks.hooks, target);
    app.hooks.error = None;
    app.hooks.form = Some(form);
}

/// `o`: open the highlighted row's file in the external editor; the list rereads it on return.
fn open_file(app: &mut App) {
    if let Some(file) = rows::highlighted_file(&app.hooks) {
        app.external_editor_file = Some(PathBuf::from(&app.hooks.hooks.files[file].path));
    }
}

fn form_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    let Some(form) = app.hooks.form.as_mut() else {
        return;
    };
    let choice = form.focused_field().is_choice();
    match key.code {
        KeyCode::Esc => {
            app.hooks.form = None;
            app.hooks.error = None;
        }
        KeyCode::Up | KeyCode::Down => {
            let down = key.code == KeyCode::Down;
            if !form.move_caret(down) {
                form.move_focus(down);
            }
        }
        KeyCode::Tab => form.move_focus(true),
        KeyCode::BackTab => form.move_focus(false),
        KeyCode::Left if choice => form.cycle(false),
        KeyCode::Right if choice => form.cycle(true),
        KeyCode::Char(' ') if form.focused_field() == FormField::Strict => form.cycle(true),
        KeyCode::Enter if key.modifiers.is_empty() => submit(app, client),
        _ if choice => {}
        _ => {
            if let Some(action) = crate::keymap::action_for(&key) {
                form.edit(action);
            }
        }
    }
}

fn submit(app: &mut App, client: &Arc<Client>) {
    let Some(form) = app.hooks.form.as_ref() else {
        return;
    };
    if app.hooks.saving {
        return;
    }
    let params = match form.request(&app.hooks.hooks, app.session.cwd.as_deref()) {
        Ok(params) => params,
        Err(error) => return app.hooks.error = Some(error),
    };
    let Some(file) = form.file(&app.hooks.hooks) else {
        return;
    };
    let change = match form.editing {
        Some(_) => Change::Edited,
        None => Change::Created,
    };
    let (path, scope) = (file.path.clone(), file.scope.clone());
    let (name, kind) = (form.name.text.trim().to_owned(), form.kind().to_owned());
    app.hooks.error = None;
    let wrap = move |answer| Event::Changed {
        change,
        name,
        path,
        scope,
        kind,
        answer,
    };
    app.hooks.saving = request(app, client, method::HOOKS_SAVE, params, wrap);
}

fn confirm_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    let Some(pending) = app.hooks.confirm.as_mut() else {
        return;
    };
    match key.code {
        KeyCode::Esc => app.hooks.confirm = None,
        KeyCode::Left | KeyCode::Right | KeyCode::Tab | KeyCode::BackTab => {
            pending.delete_focused = !pending.delete_focused;
        }
        KeyCode::Char('h') => pending.delete_focused = false,
        KeyCode::Char('l') => pending.delete_focused = true,
        KeyCode::Enter => confirm::answer(app, client),
        _ => {}
    }
}

/// A paste keeps every line in the command and description, the first line elsewhere; or fills the search field.
pub fn paste(app: &mut App, text: &str) {
    if let Some(form) = app.hooks.form.as_mut() {
        let text = match form.focused_field().is_multi_line() {
            true => multi_line(text),
            false => first_line(text).to_owned(),
        };
        for c in text.chars() {
            form.edit(Action::Insert(c));
        }
        return;
    }
    if app.hooks.confirm.is_none() && search_field::paste(&mut app.hooks.filter, text) {
        super::reset_highlight(app);
    }
}

/// A click on the search field focuses it; a click on the highlighted hook edits it, like Enter.
pub fn mouse(app: &mut App, event: MouseEvent) {
    if let Some(form) = app.hooks.form.as_mut() {
        if let crossterm::event::MouseEventKind::Down(_) = event.kind {
            form.press((event.column, event.row));
        }
        return;
    }
    if app.hooks.confirm.is_some() {
        return;
    }
    let at = (event.column, event.row);
    let click =
        crate::mouse::option_gesture(app, event, RegionId::BottomApp, |app| &mut app.hooks.list);
    let state = &mut app.hooks;
    let on_option = state.list.index_at(at).is_some();
    if search_field::press(&mut state.filter, &event, true, on_option) == Press::Field {
        return;
    }
    if let (Some(Click::Confirm(_)), false) = (click, app.hooks.saving) {
        edit(app);
    }
}
