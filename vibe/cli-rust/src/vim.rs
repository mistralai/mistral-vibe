//! Opt-in vim Normal and Insert modes for the composer (`vim_keybindings`).

mod edit;
pub mod motion;
mod normal;
mod operator;
mod plan;
mod route;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::Value;

use crate::app::{App, ChatInput};
use crate::utils::input_edit::line_bounds;
pub use edit::{caret, normal_caret};
use edit::{move_caret, replace, settle};
use motion::left;
pub use operator::Pending;
pub use plan::Plan;
pub use route::{owns, route, take_pending};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Mode {
    #[default]
    Insert,
    Normal,
}

#[derive(Debug, Default)]
pub struct Vim {
    pub enabled: bool,
    pub mode: Mode,
    /// The operator (`d`, `c`), prefix (`g`) or character command (`r`) waiting for its next key.
    pub pending: Option<Pending>,
    /// Normal mode was entered since vim mode turned on; its first entry is recorded once.
    pub used: bool,
}

/// Handle `key` in vim mode, passing the composer keys it maps to to `run`; true means exit.
pub fn handle(
    app: &mut App,
    key: KeyEvent,
    mut run: impl FnMut(&mut App, KeyEvent) -> bool,
) -> bool {
    app.chat_input.normalize_positions();
    app.chat_input.sync_mentions();
    app.chat_input.last_keystroke = Some(crate::clock::now());
    // Whatever moved the caret last, a Normal-mode key starts from a character.
    settle(app);
    if app.vim.mode == Mode::Normal || key.code == KeyCode::Esc {
        // Each Normal-mode command, and each Insert session, is its own undo step.
        app.chat_input.edit_history.checkpoint();
    }
    if app.vim.mode == Mode::Normal
        && app.feedback.message == crate::feedback::Message::Prompt
        && matches!(key.code, KeyCode::Char(_))
        && !key
            .modifiers
            .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER)
    {
        // Editing dismisses the feedback prompt, as typing does in Insert mode.
        crate::feedback::hide(app);
    }
    let submit = app.vim.mode == Mode::Normal
        && key.code == KeyCode::Enter
        && key.modifiers.is_empty()
        && !app.chat_input.full_text().is_empty();
    if app.vim.mode == Mode::Normal
        && key.code == KeyCode::Esc
        && !app.chat_input.full_text().is_empty()
    {
        // Esc in Normal mode never arms the double Esc that clears the draft.
        app.overlays.last_escape = None;
    }
    let mode = app.vim.mode;
    let plan = plan(&mut app.vim, &app.chat_input, key);
    let keeps_column = plan.keys.iter().any(|&k| {
        let k = crate::keymap::line_alias(k);
        matches!(k.code, KeyCode::Up | KeyCode::Down) && k.modifiers.is_empty()
    });
    if !keeps_column {
        app.chat_input.vertical_column = None;
    }
    // The change that opens an Insert session and its typing undo as one step.
    if app.vim.mode == Mode::Insert {
        app.chat_input.edit_history.begin_group();
    } else if mode == Mode::Insert {
        app.chat_input.edit_history.end_group();
    }
    if app.vim.mode == Mode::Normal && !app.vim.used {
        app.vim.used = true;
        crate::telemetry::vim_normal_mode_entered(app);
    }
    if let Some(to) = plan.caret {
        move_caret(app, to);
    }
    if let Some(span) = plan.replace {
        replace(app, span);
    }
    if let Some(action) = plan.restore {
        crate::composer_history::restore(app, &action);
    }
    if plan.keys.into_iter().any(|key| run(app, key)) {
        return true;
    }
    if let Some(to) = plan.after {
        move_caret(app, to);
    }
    if submit && app.chat_input.full_text().is_empty() {
        app.vim.mode = Mode::Insert;
    }
    false
}

/// Vim Insert mode, labelled on the composer and drawn with a bar caret; Normal mode shows neither.
pub fn inserting(app: &App) -> bool {
    app.vim.enabled && app.vim.mode == Mode::Insert
}

/// Follow `vim_keybindings` from a runtime snapshot; a toggle starts in Insert mode.
pub fn apply_runtime(app: &mut App, runtime: &Value) {
    let enabled = crate::startup::read_vim_keybindings(runtime);
    if enabled != app.vim.enabled {
        app.chat_input.edit_history.end_group();
        app.vim = Vim {
            enabled,
            ..Vim::default()
        };
    }
}

pub fn plan(vim: &mut Vim, chat: &ChatInput, key: KeyEvent) -> Plan {
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    match vim.mode {
        Mode::Insert if key.code == KeyCode::Esc => {
            vim.mode = Mode::Normal;
            // Leaving Insert puts the caret back on the character it followed.
            let start = line_bounds(input, cursor).0;
            Plan::caret(if cursor > start {
                left(input, cursor)
            } else {
                cursor
            })
        }
        Mode::Insert => Plan::keys(vec![key]),
        Mode::Normal => normal::normal(vim, chat, key),
    }
}

fn insert(vim: &mut Vim, plan: Plan) -> Plan {
    vim.mode = Mode::Insert;
    plan
}
