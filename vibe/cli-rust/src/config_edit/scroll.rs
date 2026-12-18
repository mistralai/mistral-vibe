//! The editor under the wheel and its text box's scrollbar.

use super::{choices, select_choice, writable_edit};
use crate::app::App;

/// Scrolls a locked field's value; drawing clamps it to the last row.
pub(super) fn scroll_read_only(app: &mut App, delta: isize) {
    if let Some(edit) = app.config_screen.edit.as_mut() {
        edit.scroll = edit.scroll.saturating_add_signed(delta);
    }
}

/// A wheel notch over the editor: `delta` is the direction, text boxes scroll MOUSE_SCROLL_STEP lines.
pub fn wheel(app: &mut App, delta: isize) {
    let step = crate::mouse::MOUSE_SCROLL_STEP as isize;
    let Some(edit) = writable_edit(app) else {
        scroll_read_only(app, delta * step);
        return;
    };
    let choices = choices(&edit.field);
    if choices.is_empty() {
        edit.scroll = edit.scroll.saturating_add_signed(delta * step);
        edit.free_scroll = true;
        return;
    }
    if edit.list.free_scroll() {
        edit.list.wheel(delta > 0, delta.unsigned_abs());
        return;
    }
    let index = edit
        .list
        .selected()
        .saturating_add_signed(delta)
        .min(choices.len() - 1);
    select_choice(edit, &choices, index);
}

/// A scrollbar drag on the text box: show from `position`, away from the caret until the next key.
pub fn scroll_to(app: &mut App, position: usize) {
    if let Some(edit) = app.config_screen.edit.as_mut() {
        edit.scroll = position;
        edit.free_scroll = true;
    }
}
