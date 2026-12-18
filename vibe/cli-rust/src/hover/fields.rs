//! Text fields: a click that only focuses one is a click target, a click that places its caret is an input.

use ratatui::layout::Rect;

use super::{hover, Hover, Look};
use crate::app::App;
use crate::mouse::MouseTarget;
use crate::search_field::Search;

/// The field under `at`, if `target` draws one there.
pub(super) fn at(
    app: &mut App,
    target: MouseTarget,
    region: Rect,
    at: (u16, u16),
) -> Option<Hover> {
    match target {
        MouseTarget::HooksForm => return hooks_form(app, at),
        MouseTarget::LoopsForm => return loops_form(app, at),
        MouseTarget::ProxySetup => return proxy(app, at),
        MouseTarget::Question => return question_other(app, at),
        MouseTarget::ConfigInput => return hover(Look::Caret, Vec::new()),
        MouseTarget::RailWindow => {
            let search = &app.tasks_panel.shown()?.search;
            let shown = search.focused || !search.query.is_empty();
            return (shown && search.area.contains(at.into())).then(|| search_look(search))?;
        }
        _ => {}
    }
    // The search row registers its own region, so a stale area from a hidden row never matches.
    let search = search_of(app, target)?;
    (search.area == region).then(|| search_look(search))?
}

/// A text field: unfocused and empty, a click only focuses it, so its row takes the tint; on the text of a focused or filled one it places the caret.
fn field(row: Rect, input: Rect, focused: bool, empty: bool, at: (u16, u16)) -> Option<Hover> {
    if !focused && empty {
        return hover(Look::Tint, vec![row]);
    }
    if input.contains(at.into()) {
        return hover(Look::Caret, Vec::new());
    }
    (!focused).then(|| Hover {
        look: Look::Tint,
        rows: vec![row],
    })
}

/// A click on a search row only focuses it, so an unfocused one is a click target.
fn search_look(search: &Search) -> Option<Hover> {
    match search.focused {
        true => hover(Look::Caret, Vec::new()),
        false => hover(Look::Tint, vec![search.area]),
    }
}

/// The search row a list target draws.
fn search_of(app: &mut App, target: MouseTarget) -> Option<&Search> {
    Some(match target {
        MouseTarget::ModelPicker => &app.model_picker.search,
        MouseTarget::Mcp => crate::mcp::search::field(app),
        MouseTarget::Plugins => &app.plugins.filter,
        MouseTarget::Hooks => &app.hooks.filter,
        MouseTarget::TrustedFolders => &app.trusted_folders.filter,
        MouseTarget::Skills => &app.skills_browser.search,
        MouseTarget::Config => &app.config_screen.search,
        MouseTarget::ReleaseNotes => &app.release_notes.search,
        _ => return None,
    })
}

/// A `/hooks` form row: a text field, or a choice a click focuses.
fn hooks_form(app: &App, at: (u16, u16)) -> Option<Hover> {
    let form = app.hooks.form.as_ref()?;
    let (which, row, input) = form
        .areas
        .iter()
        .find(|(_, row, _)| row.contains(at.into()))?;
    let focused = *which == form.focused_field();
    match form.field(*which) {
        Some(text) => field(*row, *input, focused, text.text.is_empty(), at),
        None => (!focused).then(|| Hover {
            look: Look::Tint,
            rows: vec![*row],
        }),
    }
}

/// A `/loop` form field.
fn loops_form(app: &App, at: (u16, u16)) -> Option<Hover> {
    use crate::loops::FormField;
    let form = app.loops.form.as_ref()?;
    let area = form
        .areas
        .iter()
        .find(|area| area.row.contains(at.into()))?;
    let text = match area.field {
        FormField::Title => &form.title,
        FormField::Schedule => &form.schedule,
        FormField::Instructions => &form.instructions,
    };
    let focused = area.field == form.focused_field();
    field(area.row, area.input, focused, text.text.is_empty(), at)
}

/// A `/proxy-setup` variable's input.
fn proxy(app: &App, at: (u16, u16)) -> Option<Hover> {
    let state = &app.proxy_setup;
    let &(index, area) = state
        .input_areas
        .iter()
        .find(|(_, area)| area.contains(at.into()))?;
    let empty = state.inputs.get(index)?.field.text.is_empty();
    field(area, area, index == state.focused, empty, at)
}

/// The question's free-text field; an unfocused empty one is its option row, which takes the row's tint.
fn question_other(app: &App, at: (u16, u16)) -> Option<Hover> {
    use crate::question_app::{is_other_selected, on_other_row, other_caret_at, other_text};
    // No field means no question, so this check must come before `on_other_row`, which needs one.
    other_caret_at(app, at.0, at.1)?;
    if !on_other_row(app, at) {
        return None;
    }
    let empty = other_text(app, app.question_app.current_question_idx).is_empty();
    (is_other_selected(app) || !empty).then(|| Hover {
        look: Look::Caret,
        rows: Vec::new(),
    })
}

/// The `/sessions` rename modal owns the mouse: its title is an input, and nothing behind it takes a hover.
pub(super) fn rename(app: &App, at: (u16, u16)) -> Option<Hover> {
    let rename = app.sessions_page.rename.as_ref()?;
    rename.area.contains(at.into()).then(|| Hover {
        look: Look::Caret,
        rows: Vec::new(),
    })
}
