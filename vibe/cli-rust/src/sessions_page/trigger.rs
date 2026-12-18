//! Left on an empty composer opens the Sessions page; anywhere else it moves the caret.

use crossterm::event::{KeyCode, KeyEvent};

use crate::app::{App, Status};
use crate::input_modes::InputMode;

/// Whether an unmodified Left in the composer would open the Sessions page right now.
pub fn left_opens_now(app: &App) -> bool {
    !matches!(app.session.status, Status::Failed)
        && !crate::startup_input::ignores_input(app)
        && !super::switching(app)
        && !crate::commands::clear::blocks(app)
        && !app.recording_active()
        && crate::input::composer_reachable(app)
        && app.chat_input.mode == InputMode::Prompt
        && app.chat_input.full_text().is_empty()
        && !crate::completion_manager::is_open(app)
        && app.queue.selected.is_none()
        && !app.queue.editing
        && app.reverse_search.is_none()
        && !(app.vim.enabled && app.vim.pending.is_some())
        && !crate::vim::is_visual(app)
}

/// Whether `key` opens the page instead of reaching the composer, accounting for a vim command taken before dispatch.
pub fn left_opens(app: &App, key: &KeyEvent, vim_pending: Option<crate::vim::Pending>) -> bool {
    key.code == KeyCode::Left
        && key.modifiers.is_empty()
        && !(app.vim.enabled && vim_pending.is_some())
        && left_opens_now(app)
}
