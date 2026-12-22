//! Page and edge keys: they page the draft's caret, then scroll the conversation.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use crate::app::App;
use crate::focus::Focus;
use crate::hints::key;
use crate::mouse::{covered_rows, scroll_chat, MouseTarget};

/// PageUp/PageDown page the conversation once the caret cannot page the draft any
/// further, Shift+PageUp/PageDown always; Home/End jump to its top or bottom on an
/// empty prompt, Ctrl+Home/End always, so they never take line editing from a draft.
pub fn handle(app: &mut App, key: &KeyEvent) -> bool {
    let plain = key.modifiers.is_empty();
    let ctrl = key.modifiers == KeyModifiers::CONTROL;
    match key.code {
        KeyCode::PageUp | KeyCode::PageDown if plain => {
            let up = key.code == KeyCode::PageUp;
            if !move_cursor_page(app, !up) {
                page(app, up);
            }
        }
        KeyCode::PageUp | KeyCode::PageDown if key.modifiers == KeyModifiers::SHIFT => {
            page(app, key.code == KeyCode::PageUp);
        }
        KeyCode::Home if ctrl || (plain && prompt_empty(app)) => home(app),
        KeyCode::End if ctrl || (plain && prompt_empty(app)) => {
            scroll_chat(app, false, u16::MAX);
        }
        _ => return false,
    }
    true
}

/// Whether the prompt holds nothing, mode prefix included: plain Home and End then move the conversation.
fn prompt_empty(app: &App) -> bool {
    app.chat_input.input.is_empty() && app.chat_input.mode.prefix().is_none()
}

/// The key that returns the conversation to its bottom, when such a key would reach [`handle`] now.
pub fn jump_key(app: &App) -> Option<&'static str> {
    // Navigation mode hands a key it does not use to the prompt, unless a window is open or it was set over an answer box.
    let prompt_next = match app.focus() {
        Focus::Composer => true,
        Focus::Rail => !crate::rail::window_open(app) && !crate::rail::over_answer(app),
        _ => false,
    };
    let reaches = prompt_next
        && crate::input::queue_yields_keys(app)
        && app.reverse_search.is_none()
        && !app.recording_active();
    reaches.then(|| match prompt_empty(app) {
        true => key::END,
        false => key::CTRL_END,
    })
}

/// Page the caret through the draft; false when it cannot move that way.
fn move_cursor_page(app: &mut App, down: bool) -> bool {
    let from = app.chat_input.cursor;
    let target = crate::ui::chat_input::page_cursor(app, down);
    if target == from {
        return false;
    }
    app.chat_input.scroll = None;
    app.chat_input.anchor = None;
    app.chat_input.cursor = target;
    app.chat_input.snap_cursor(from);
    crate::input::mark_cursor_moved(app);
    crate::completion_manager::refresh(app);
    true
}

/// Scroll one transcript page, the step of a scrollbar track click.
fn page(app: &mut App, up: bool) {
    let Some(height) = app
        .view
        .mouse_regions
        .iter()
        .rev()
        .find(|region| region.target == MouseTarget::Transcript && region.scrollbar.is_none())
        .map(|region| region.area.height)
    else {
        return;
    };
    let step =
        crate::ui::scrollbar::page_step(height.into(), covered_rows(app, MouseTarget::Transcript));
    scroll_chat(app, up, u16::try_from(step).unwrap_or(u16::MAX));
}

/// Jump to the conversation's first row and hold it there while older history pages in.
fn home(app: &mut App) {
    scroll_chat(app, true, u16::MAX);
    app.view.top_pin = Some(app.view.scroll_target);
}
