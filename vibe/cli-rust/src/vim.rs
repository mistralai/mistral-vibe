//! Opt-in vim Normal, Visual and Insert modes for the composer (`vim_keybindings`).

mod count;
mod edit;
mod find;
pub mod motion;
mod normal;
mod object;
mod operator;
mod plan;
mod register;
mod repeat;
mod route;
mod visual;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::Value;

use crate::app::{App, ChatInput};
use crate::utils::input_edit::line_bounds;
use edit::{apply, copy, move_caret, settle, stick_to_line_ends, store};
pub use edit::{caret, normal_caret};
pub use find::Find;
use motion::left;
use normal::normal;
pub use operator::Pending;
pub use plan::Plan;
pub use route::{owns, route, take_pending};
use visual::visual;
pub use visual::{selection, VisualKind};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Mode {
    #[default]
    Insert,
    Normal,
    Visual {
        kind: VisualKind,
        anchor: usize,
    },
}

#[derive(Debug, Default)]
pub struct Vim {
    pub enabled: bool,
    pub mode: Mode,
    /// The count, operator (`d`, `c`, `y`), prefix (`g`) or character command (`r`, `f`...) waiting for its next key.
    pub pending: Option<Pending>,
    /// The count being typed, read only while a command is pending.
    pub count: Option<usize>,
    /// The count typed before the pending operator.
    pub op_count: Option<usize>,
    /// The command being typed and the last change, for `.`.
    pub repeat: repeat::Repeat,
    /// The last `f`, `F`, `t` or `T`, which `;` and `,` repeat.
    pub find: Option<Find>,
    /// Normal mode was entered since vim mode turned on; its first entry is recorded once.
    pub used: bool,
}

/// Handle `key` in vim mode, passing the composer keys it maps to to `run`; true means exit.
pub fn handle(
    app: &mut App,
    key: KeyEvent,
    mut run: impl FnMut(&mut App, KeyEvent) -> bool,
) -> bool {
    dispatch(app, key, &mut run)
}

/// `handle` without its generic `run`, so `.` can replay keys through it.
fn dispatch(app: &mut App, key: KeyEvent, run: &mut dyn FnMut(&mut App, KeyEvent) -> bool) -> bool {
    app.chat_input.normalize_positions();
    app.chat_input.sync_mentions();
    app.chat_input.last_keystroke = Some(crate::clock::now());
    // Whatever moved the caret last, a Normal-mode key starts from a character.
    settle(app);
    if app.vim.mode != Mode::Insert || key.code == KeyCode::Esc {
        // Each Normal/Visual command, and each Insert session, is its own undo step.
        app.chat_input.edit_history.checkpoint();
    }
    if app.vim.mode != Mode::Insert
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
    if app.vim.mode != Mode::Insert
        && key.code == KeyCode::Esc
        && !app.chat_input.full_text().is_empty()
    {
        // Esc in Normal or Visual mode never arms the double Esc that clears the draft.
        app.overlays.last_escape = None;
    }
    let mode = app.vim.mode;
    if mode == Mode::Normal
        && key == KeyEvent::new(KeyCode::Char('.'), KeyModifiers::NONE)
        && matches!(app.vim.pending, None | Some(Pending::Count))
    {
        let count = app
            .vim
            .pending
            .take()
            .and_then(|_| count::take(&mut app.vim));
        return repeat::dot(app, count, run);
    }
    if mode == Mode::Normal && app.vim.pending.is_none() {
        app.vim.repeat.start();
    }
    if mode == Mode::Insert && key.code == KeyCode::Esc && repeat::retype(app, run) {
        return true;
    }
    let plan = plan(&mut app.vim, &app.chat_input, key);
    let edited = plan.edit.is_some();
    // A key that neither moves the caret nor edits (`v`, an operator, Esc) keeps the column `j` and `k` aim at.
    let still = plan.caret.is_none()
        && plan.edit.is_none()
        && plan.restore.is_none()
        && plan.after.is_none()
        && plan.keys.is_empty();
    let keeps_column = still
        || plan.keys.iter().any(|&k| {
            let k = crate::keymap::line_alias(k);
            matches!(k.code, KeyCode::Up | KeyCode::Down) && k.modifiers.is_empty()
        });
    if !keeps_column {
        app.chat_input.vertical_column = None;
    }
    // A native selection never outlives the start of a Visual one.
    if mode == Mode::Normal && matches!(app.vim.mode, Mode::Visual { .. }) {
        app.chat_input.anchor = None;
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
    // Deleting from an empty draft keeps the register, as in vim's empty buffer.
    if let Some(register) = plan
        .register
        .filter(|_| plan.copy || !app.chat_input.input.is_empty())
    {
        store(app, register);
    }
    if plan.copy {
        copy(app);
    }
    if let Some(to) = plan.caret {
        move_caret(app, to);
    }
    if plan.eol {
        stick_to_line_ends(&mut app.chat_input);
    }
    if let Some(edit) = plan.edit {
        let undo_at = plan.undo_at.unwrap_or(edit.from);
        apply(app, edit, undo_at);
    }
    if let Some((action, times)) = plan.restore {
        // Undo and redo both leave the caret where the change began, as vim does.
        for _ in 0..times {
            crate::composer_history::restore(app, &action, true);
        }
    }
    // A counted `j` or `k` stops at the draft's edge, and fails there as in Vim, instead of recalling history.
    let counted = plan.counted;
    for key in plan.keys {
        let down = key.code == KeyCode::Down;
        if counted && !crate::ui::chat_input::vertical_move(app, down).2 {
            break;
        }
        if run(app, key) {
            return true;
        }
    }
    repeat::after(&mut app.vim, mode, &key, edited);
    if app.chat_input.anchor.is_some() {
        exit_visual(app);
    }
    if let Some(to) = plan.after {
        move_caret(app, to);
    }
    if submit && app.chat_input.full_text().is_empty() {
        app.vim.mode = Mode::Insert;
    }
    false
}

/// Vim Insert mode, drawn with a terminal bar caret.
pub fn inserting(app: &App) -> bool {
    app.vim.enabled && app.vim.mode == Mode::Insert
}

/// `text` was pasted into the composer: an Insert session's `.` types it again.
pub fn pasted(app: &mut App, text: &str) {
    if inserting(app) {
        app.vim.repeat.paste(text);
    }
}

/// A click moved the caret: an Insert session's `.` then repeats only what is typed after it, as in Vim.
pub fn clicked(app: &mut App) {
    if inserting(app) {
        app.vim.repeat.restart();
    }
}

/// Whether vim mode consumes Esc itself (Insert or Visual mode).
pub fn takes_esc(app: &App) -> bool {
    app.vim.enabled && !matches!(app.vim.mode, Mode::Normal)
}

/// Whether vim Visual or Visual Line mode is active.
pub fn is_visual(app: &App) -> bool {
    app.vim.enabled && matches!(app.vim.mode, Mode::Visual { .. })
}

/// Whether composer autocomplete popups may open (Insert mode, or when vim mode is off).
pub fn allows_completion(app: &App) -> bool {
    !app.vim.enabled || app.vim.mode == Mode::Insert
}

/// Leave Visual mode back to Normal mode if active (used when an external edit mutates the draft).
pub fn exit_visual(app: &mut App) {
    if matches!(app.vim.mode, Mode::Visual { .. }) {
        app.vim.pending = None;
        app.vim.mode = Mode::Normal;
    }
}

/// Composer border label for the current vim mode; Normal mode shows none.
pub fn mode_label(app: &App) -> Option<&'static str> {
    if !app.vim.enabled {
        return None;
    }
    match app.vim.mode {
        Mode::Insert => Some(" INSERT "),
        Mode::Normal => None,
        Mode::Visual {
            kind: VisualKind::Char,
            ..
        } => Some(" VISUAL "),
        Mode::Visual {
            kind: VisualKind::Line,
            ..
        } => Some(" VISUAL LINE "),
    }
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
        Mode::Normal => normal(vim, chat, key),
        Mode::Visual { kind, anchor } => visual(vim, kind, anchor, chat, key),
    }
}

fn insert(vim: &mut Vim, plan: Plan) -> Plan {
    vim.mode = Mode::Insert;
    plan
}
