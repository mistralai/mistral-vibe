//! The editor's text box under the mouse and the clipboard, as the composer does it.

use ratatui::layout::Rect;

use super::ConfigEdit;
use crate::app::App;
use crate::chat_input::{self, Action};
use crate::focus::Focus;
use crate::selection::Granularity;
use crate::utils::input_edit;

/// A press: the caret at the cell, a double click selects the word, a triple click the line.
pub fn press(app: &mut App, at: (u16, u16)) {
    let Some(edit) = editable(app) else {
        return;
    };
    // A press on the box's border places no caret, as the composer's borders do.
    if !edit.text_area.contains(at.into()) {
        edit.press = None;
        return;
    }
    let granularity = edit.chain.press(at, crate::clock::now());
    let offset = offset_at(edit, at);
    super::history::end_run(edit);
    edit.press = Some(offset);
    edit.free_scroll = false;
    let (anchor, cursor) = match granularity {
        Granularity::Char => (offset, offset),
        Granularity::Word => {
            input_edit::word_bounds(&edit.draft, offset).unwrap_or((offset, offset))
        }
        Granularity::Paragraph => input_edit::line_bounds(&edit.draft, offset),
    };
    edit.anchor = (anchor != cursor).then_some(anchor);
    edit.cursor = cursor;
}

/// A drag from the press: select up to the cell under the pointer.
pub fn drag(app: &mut App, at: (u16, u16)) {
    let Some(edit) = editable(app) else {
        return;
    };
    let head = offset_at(edit, at);
    let anchor = edit.press.unwrap_or(edit.cursor);
    edit.anchor = (anchor != head).then_some(anchor);
    edit.cursor = head;
}

/// The end of a gesture: with auto-copy on, a selection is copied, as in the composer.
pub fn release(app: &mut App) {
    let Some(edit) = app.config_screen.edit.as_ref() else {
        return;
    };
    if let Some(text) = chat_input::selected_text(&edit.draft, edit.cursor, edit.anchor) {
        crate::ui::notice::copy_if_autocopy(app, &text);
    }
}

pub fn has_selection(app: &App) -> bool {
    let Some(edit) = app.config_screen.edit.as_ref() else {
        return false;
    };
    chat_input::selection_range(&edit.draft, edit.cursor, edit.anchor).is_some()
}

/// Copy the selected text, as Ctrl+C and the copy keys do in the composer; false when nothing is selected.
pub fn copy_selection(app: &mut App) -> bool {
    if app.focus() != Focus::Config || !has_selection(app) {
        return false;
    }
    let Some(edit) = app.config_screen.edit.as_ref() else {
        return false;
    };
    if let Some(text) = chat_input::selected_text(&edit.draft, edit.cursor, edit.anchor) {
        crate::clipboard::copy_to_clipboard(&text);
    }
    true
}

/// Ctrl+X: copy the selection and delete it.
pub(super) fn cut(edit: &mut ConfigEdit) {
    let Some(text) = chat_input::selected_text(&edit.draft, edit.cursor, edit.anchor) else {
        return;
    };
    crate::clipboard::copy_to_clipboard(&text);
    super::history::record(edit);
    chat_input::apply(
        &Action::DeleteLeft,
        &mut edit.draft,
        &mut edit.cursor,
        &mut edit.anchor,
    );
    edit.error = None;
}

fn editable(app: &mut App) -> Option<&mut ConfigEdit> {
    let edit = app.config_screen.edit.as_mut()?;
    (edit.field.writable && super::choices(&edit.field).is_empty()).then_some(edit)
}

/// The draft offset of the cell at `at`, clamped into the box's painted window.
fn offset_at(edit: &ConfigEdit, at: (u16, u16)) -> usize {
    let area: Rect = edit.text_area;
    let at = clamp_cell(area, at);
    let row = edit.scroll + usize::from(at.1.saturating_sub(area.y));
    let column = usize::from(at.0.saturating_sub(area.x).min(area.width));
    crate::ui::config_edit::offset_at(&edit.draft, edit.cursor, area.width, row, column)
}

/// The cell clamped into `area`: a drag past a border stops at the painted window's edge.
fn clamp_cell(area: Rect, at: (u16, u16)) -> (u16, u16) {
    let right = area.right().saturating_sub(1).max(area.x);
    let bottom = area.bottom().saturating_sub(1).max(area.y);
    (at.0.clamp(area.x, right), at.1.clamp(area.y, bottom))
}
