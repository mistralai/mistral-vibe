//! Typed editor behavior for `/config` fields.

mod history;
mod input;
mod reload;
mod scroll;
mod text;
mod value;
mod warnings;

use std::sync::Arc;

use crate::server::Client;
use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseEvent};
use tokio::sync::mpsc;

use crate::app::App;
use crate::config::{self, ConfigField};
use crate::option_list::{OptionList, SingleAction};
use crate::selection::ClickChain;
use value::{parse_value, raw_text};

pub use reload::reloaded;
pub use scroll::{scroll_to, wheel};
pub use text::{copy_selection, drag, has_selection, press, release};
pub use warnings::{leave, shadowed_by};

pub struct ConfigEdit {
    pub field: ConfigField,
    pub draft: String,
    /// The draft as the editor opened: a click elsewhere leaves only an unchanged one.
    pub opened: String,
    pub cursor: usize,
    /// The other end of the text selection, as in the composer.
    pub anchor: Option<usize>,
    /// Where the press that started a mouse selection landed.
    pub press: Option<usize>,
    /// The box's own click chain: its multi-clicks select here and nowhere else.
    pub chain: ClickChain,
    /// The text box's inner area from the last draw, for clicks.
    pub text_area: ratatui::layout::Rect,
    pub input_width: Option<u16>,
    /// First visible row of the text editor.
    pub scroll: usize,
    /// The wheel moved the text box away from the caret, until the next key or click.
    pub free_scroll: bool,
    pub target: usize,
    /// The save-target rows' highlight and hit map, following `target`.
    pub targets: OptionList<SingleAction>,
    pub error: Option<String>,
    /// Undo and redo steps of the draft.
    pub history: history::DraftHistory,
    /// Highlighted choice and the choice-list viewport.
    pub list: OptionList<SingleAction>,
}

/// The edit open on a field it may write: a locked field only shows its value and layers.
pub(super) fn writable_edit(app: &mut App) -> Option<&mut ConfigEdit> {
    app.config_screen
        .edit
        .as_mut()
        .filter(|edit| edit.field.writable)
}

pub fn open(app: &mut App, field: ConfigField) {
    let choices = choices(&field);
    let mut draft = raw_text(&field.raw_value, &field.kind);
    if !field.writable {
        // A locked field shows its value as is, even one outside the choices,
        // under the label the settings list gives it.
        if !choices.is_empty() {
            draft = choice_label(&field, &draft);
        }
    } else if !choices.is_empty() && !choices.contains(&draft) {
        draft.clone_from(&choices[0]);
    }
    let selected = choices.iter().position(|choice| *choice == draft);
    app.config_screen.edit = Some(ConfigEdit {
        cursor: draft.len(),
        anchor: None,
        press: None,
        chain: Default::default(),
        text_area: ratatui::layout::Rect::default(),
        input_width: None,
        opened: draft.clone(),
        draft,
        scroll: 0,
        free_scroll: false,
        target: default_target(&field, &app.config_screen.targets),
        targets: OptionList::new(default_target(&field, &app.config_screen.targets)),
        field,
        error: None,
        history: Default::default(),
        list: OptionList::new(selected.unwrap_or_default()),
    });
}

/// Preselect the layer the value currently comes from, so saving rewrites it
/// instead of shadowing it from another layer. Layers are highest priority first.
fn default_target(field: &ConfigField, targets: &[String]) -> usize {
    field
        .layers
        .iter()
        .find_map(|(layer, _)| targets.iter().position(|target| target == layer))
        .unwrap_or(0)
}

pub fn handle_key(
    app: &mut App,
    client: &Arc<Client>,
    tx: &mpsc::Sender<config::Loaded>,
    key: KeyEvent,
) {
    if key.code == KeyCode::Esc {
        app.config_screen.edit = None;
        return;
    }
    if writable_edit(app).is_none() {
        match key.code {
            KeyCode::Up | KeyCode::Char('k') => scroll::scroll_read_only(app, -1),
            KeyCode::Down | KeyCode::Char('j') => scroll::scroll_read_only(app, 1),
            _ => {}
        }
        return;
    }
    if key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('s') {
        commit(app, client, tx);
        return;
    }
    if key.code == KeyCode::Enter
        && app
            .config_screen
            .edit
            .as_ref()
            .is_some_and(|edit| !is_multiline(&edit.field) || !choices(&edit.field).is_empty())
    {
        commit(app, client, tx);
        return;
    }
    let Some(edit) = app.config_screen.edit.as_mut() else {
        return;
    };
    let choices = choices(&edit.field);
    if choices.is_empty() && !matches!(key.code, KeyCode::Tab | KeyCode::BackTab) {
        input::handle_key(edit, key);
        return;
    }
    match key.code {
        KeyCode::Tab | KeyCode::BackTab if !app.config_screen.targets.is_empty() => {
            let len = app.config_screen.targets.len();
            edit.targets
                .step(key.code == KeyCode::Tab, len, true, |_| true);
            edit.target = edit.targets.selected();
        }
        KeyCode::Up | KeyCode::Char('k') | KeyCode::Down | KeyCode::Char('j')
            if !choices.is_empty() =>
        {
            let down = matches!(key.code, KeyCode::Down | KeyCode::Char('j'));
            edit.list.step(down, choices.len(), true, |_| true);
            let index = edit.list.selected();
            select_choice(edit, &choices, index);
        }
        _ => {}
    }
}

pub fn resized(app: &mut App) {
    if let Some(edit) = app.config_screen.edit.as_mut() {
        edit.input_width = None;
    }
}

/// A click on a save-target row chooses it.
pub fn target_mouse(app: &mut App, event: MouseEvent) {
    let Some(edit) = writable_edit(app) else {
        return;
    };
    if let Some(index) = edit.targets.mouse(event) {
        edit.targets.select(index);
        edit.target = index;
    }
}

/// A click on a choice picks it; returns whether to commit.
pub fn mouse(app: &mut App, event: MouseEvent) -> bool {
    let Some(edit) = writable_edit(app) else {
        return false;
    };
    let Some(index) = edit.list.mouse(event) else {
        return false;
    };
    select_choice(edit, &choices(&edit.field), index);
    true
}

pub fn paste(app: &mut App, text: String) {
    let Some(edit) = writable_edit(app) else {
        return;
    };
    if choices(&edit.field).is_empty() {
        let text = text.replace("\r\n", "\n").replace('\r', "\n");
        history::record(edit);
        if edit.anchor.is_some() {
            let action = crate::chat_input::Action::DeleteLeft;
            crate::chat_input::apply(&action, &mut edit.draft, &mut edit.cursor, &mut edit.anchor);
        }
        crate::utils::input_edit::insert(&mut edit.draft, &mut edit.cursor, &text);
        edit.error = None;
    }
}

pub fn choices(field: &ConfigField) -> Vec<String> {
    match field.kind.as_str() {
        "bool" => vec!["True".to_owned(), "False".to_owned()],
        "enum" => field.enum_choices.clone(),
        _ => Vec::new(),
    }
}

pub(super) fn select_choice(edit: &mut ConfigEdit, choices: &[String], index: usize) {
    if let Some(choice) = choices.get(index) {
        edit.draft.clone_from(choice);
        edit.cursor = edit.draft.len();
        edit.list.select(index);
    }
}

pub fn choice_label(field: &ConfigField, choice: &str) -> String {
    match (field.kind.as_str(), choice) {
        ("bool", "True") => "On".to_owned(),
        ("bool", "False") => "Off".to_owned(),
        _ => field
            .value_labels
            .get(choice)
            .cloned()
            .unwrap_or_else(|| choice.to_owned()),
    }
}

/// The choice matching the field's value now.
pub fn current_choice(field: &ConfigField) -> String {
    raw_text(&field.raw_value, &field.kind)
}

pub fn is_multiline(field: &ConfigField) -> bool {
    matches!(field.kind.as_str(), "list" | "complex")
}

pub(crate) fn commit(app: &mut App, client: &Arc<Client>, tx: &mpsc::Sender<config::Loaded>) {
    if writable_edit(app).is_none() {
        return;
    }
    let Some(mut edit) = app.config_screen.edit.take() else {
        return;
    };
    match parse_value(&edit.draft, &edit.field.kind) {
        Ok(value) => {
            let target = app
                .config_screen
                .targets
                .get(edit.target)
                .cloned()
                .unwrap_or_default();
            config::write(app, client, tx, edit.field, "set", value, target)
        }
        Err(text) => {
            edit.error = Some(text);
            app.config_screen.edit = Some(edit);
        }
    }
}
