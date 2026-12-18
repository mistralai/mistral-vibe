//! Config draft editing: the chat input keymap and actions, selection included.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::{is_multiline, ConfigEdit};
use crate::chat_input::{apply, Action};
use crate::keymap;

pub(super) fn handle_key(edit: &mut ConfigEdit, key: KeyEvent) {
    edit.free_scroll = false;
    let multiline = is_multiline(&edit.field);
    if key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('x') {
        super::text::cut(edit);
        return;
    }
    if multiline && matches!(key.code, KeyCode::Up | KeyCode::Down) && key.modifiers.is_empty() {
        let cursor = crate::ui::config_edit::vertical_cursor(edit, key.code == KeyCode::Down);
        jump(edit, cursor);
        return;
    }
    let control = key.modifiers.contains(KeyModifiers::CONTROL);
    let action = match key.code {
        // Ctrl+Home/End move to the draft bounds; the chat input has no such binding.
        KeyCode::Home if control => return jump(edit, 0),
        KeyCode::End if control => return jump(edit, edit.draft.len()),
        KeyCode::Enter if multiline => Action::Insert('\n'),
        _ => match keymap::action_for(&key) {
            Some(action) => action,
            None => return,
        },
    };
    // A single-line field never takes a newline (Ctrl+J, Shift+Enter).
    if !multiline && action == Action::Insert('\n') {
        return;
    }
    if super::history::handle(edit, &action) {
        return;
    }
    apply(&action, &mut edit.draft, &mut edit.cursor, &mut edit.anchor);
    if action.is_edit() {
        edit.error = None;
    }
}

/// A caret jump the chat input does not bind: drop the selection and end the undo run.
fn jump(edit: &mut ConfigEdit, cursor: usize) {
    edit.anchor = None;
    edit.cursor = cursor;
    super::history::end_run(edit);
}
