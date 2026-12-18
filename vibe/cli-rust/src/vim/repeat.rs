//! `.` repeats the last Normal-mode change, and a count on `i`, `a`, `I`, `A`, `o` or `O` types its text again.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::{count, Mode, Vim};
use crate::app::App;
use crate::chat_input::Action;

/// The most keys an Insert count replays when its text cannot be typed in one go, as each key costs a full composer update.
const MAX_REPLAY: usize = 1_000;

/// A key of a change, or text pasted during its Insert session.
#[derive(Debug, Clone)]
enum Step {
    Key(KeyEvent),
    Paste(String),
}

/// A recorded change: its count, its steps, and where its Insert session starts in them.
#[derive(Debug, Clone, Default)]
struct Change {
    count: Option<usize>,
    steps: Vec<Step>,
    insert: Option<usize>,
}

/// The Normal-mode command being typed, and the last change, which `.` replays.
#[derive(Debug, Default)]
pub struct Repeat {
    /// The keys being typed belong to a Normal-mode command.
    recording: bool,
    /// The command being typed; its count is set as the command reads it.
    change: Change,
    /// A key `.` cannot type again (a selection, undo, Ctrl+Y, a completion) ended what the Insert session records.
    stopped: bool,
    /// The command ran a delete or change, which counts as a change even when it took nothing.
    changed: bool,
    /// How many more times an Insert count types the session's text when it ends.
    pub(super) times: usize,
    /// Each further time opens a line first (`o`, `O`).
    pub(super) open: bool,
    last: Option<Change>,
}

impl Repeat {
    /// Start recording a Normal-mode command.
    pub(super) fn start(&mut self) {
        *self = Self {
            recording: true,
            last: self.last.take(),
            ..Self::default()
        };
    }

    /// Record a key of the Normal-mode command being typed.
    pub(super) fn record(&mut self, key: KeyEvent) {
        if self.recording {
            self.change.steps.push(Step::Key(key));
        }
    }

    /// The count the command being typed runs with.
    pub(super) fn count(&mut self, count: Option<usize>) {
        self.change.count = count;
    }

    /// Count the command as a change even if it left the draft as it was, as Vim does for an empty `d0` or `X`.
    pub(super) fn ran(&mut self) {
        self.changed = true;
    }

    /// Record text pasted during the Insert session, which `.` types again like typed keys.
    pub(super) fn paste(&mut self, text: &str) {
        if self.recording && self.change.insert.is_some() && !self.stopped {
            self.change.steps.push(Step::Paste(text.to_owned()));
        }
    }

    /// The caret moved during the Insert session: as in Vim, the change becomes an `i` of what is typed next, without its count.
    pub(super) fn restart(&mut self) {
        if !self.recording || self.change.insert.is_none() {
            return;
        }
        self.change = Change {
            count: None,
            steps: vec![Step::Key(KeyEvent::new(
                KeyCode::Char('i'),
                KeyModifiers::NONE,
            ))],
            insert: Some(1),
        };
        (self.times, self.stopped) = (0, false);
    }

    /// A key `.` cannot type again ended the Insert session's recording: an Insert count, which the session
    /// drops, is dropped from what `.` replays too.
    fn stop(&mut self) {
        self.stopped = true;
        if self.times > 0 {
            self.change.count = None;
        }
    }

    fn finish(&mut self) {
        self.last = Some(std::mem::take(&mut self.change));
        self.recording = false;
    }
}

/// Record an Insert-session `key` as Vim's redo buffer does: an edit (text, Backspace, Ctrl+W...) is
/// typed again, a caret move restarts the change, and another key (a selection, undo, Ctrl+Y, a completion)
/// ends what `.` types.
fn insert_key(repeat: &mut Repeat, key: &KeyEvent) {
    if repeat.stopped {
        return;
    }
    match crate::keymap::action_for(key) {
        Some(action) if action.is_edit() => repeat.change.steps.push(Step::Key(*key)),
        Some(
            Action::CursorLeft
            | Action::CursorRight
            | Action::CursorWordLeft
            | Action::CursorWordRight
            | Action::CursorLineStart
            | Action::CursorLineEnd,
        ) => repeat.restart(),
        None if matches!(key.code, KeyCode::Up | KeyCode::Down) => repeat.restart(),
        _ => repeat.stop(),
    }
}

/// Track the command `key` belongs to, which ran in `before` mode and `edited` the draft: a finished
/// Normal-mode change becomes the last change, a Visual-mode one leaves none.
pub(super) fn after(vim: &mut Vim, before: Mode, key: &KeyEvent, edited: bool) {
    let entered = vim.mode == Mode::Insert;
    let repeat = &mut vim.repeat;
    match before {
        Mode::Normal if entered => repeat.change.insert = Some(repeat.change.steps.len()),
        Mode::Normal if (edited || repeat.changed) && vim.pending.is_none() => repeat.finish(),
        Mode::Insert if !repeat.recording || repeat.change.insert.is_none() => {}
        Mode::Insert if key.code == KeyCode::Esc => {
            repeat.change.steps.push(Step::Key(*key));
            repeat.finish();
        }
        Mode::Insert => insert_key(repeat, key),
        Mode::Visual { .. } if edited || entered => {
            repeat.last = None;
            repeat.recording = false;
        }
        _ => {}
    }
}

/// The text the Insert session's `steps` leave when they only type text and Backspace over it; else
/// (a paste, Ctrl+W, a Backspace into earlier text) only replaying them gives the composer's result.
fn typed_text(steps: &[Step]) -> Option<String> {
    let (mut text, mut cursor, mut anchor) = (String::new(), 0, None);
    for step in steps {
        let Step::Key(key) = step else {
            return None;
        };
        let action = crate::keymap::action_for(key)?;
        match action {
            Action::Insert(_) => {}
            Action::DeleteLeft if cursor > 0 => {}
            _ => return None,
        }
        crate::chat_input::apply(&action, &mut text, &mut cursor, &mut anchor);
    }
    Some(text)
}

/// Insert `text` at the caret as one edit of the Insert session's undo step.
fn insert(app: &mut App, text: &str) {
    let before = crate::edit_history::Snapshot::capture(&app.chat_input);
    crate::composer_yank::insert(app, text);
    app.chat_input
        .record_edit(before, true, crate::clock::now());
}

/// Paste `text` again through the composer. Callers end the paste-again offer through `fresh_pastes` once per
/// repetition, before its Insert text, so a replay's pastes expand only each other, as in the session it repeats.
fn paste(app: &mut App, text: &str) {
    crate::input::handle_paste(app, text.to_owned());
}

/// End the paste-again offer before Insert text that pastes; text that only types leaves the offer to the edits it
/// makes, as the session it repeats did.
fn fresh_pastes(app: &mut App, typed: &[Step]) {
    if typed.iter().any(|step| matches!(step, Step::Paste(_))) {
        crate::long_paste::dismiss(app);
    }
}

/// Run `step` as if typed or pasted now.
fn replay(app: &mut App, step: &Step, run: &mut dyn FnMut(&mut App, KeyEvent) -> bool) -> bool {
    match step {
        Step::Key(key) => super::dispatch(app, *key, run),
        Step::Paste(text) => {
            paste(app, text);
            false
        }
    }
}

/// When Esc ends an Insert session that took a count, type its text again that many more times.
pub(super) fn retype(app: &mut App, run: &mut dyn FnMut(&mut App, KeyEvent) -> bool) -> bool {
    let repeat = &mut app.vim.repeat;
    let times = std::mem::take(&mut repeat.times);
    let Some(from) = repeat
        .change
        .insert
        .filter(|_| repeat.recording && !repeat.stopped && times > 0)
    else {
        return false;
    };
    let (typed, open) = (repeat.change.steps[from..].to_vec(), repeat.open);
    let sep = if open { "\n" } else { "" };
    if let Some(text) = typed_text(&typed) {
        let once = format!("{sep}{text}");
        if count::fits(once.len(), times) {
            insert(app, &once.repeat(times));
        }
        return false;
    }
    let pasted: usize = typed
        .iter()
        .map(|step| match step {
            Step::Paste(text) => text.len(),
            Step::Key(_) => 0,
        })
        .sum();
    if typed.len().saturating_mul(times) > MAX_REPLAY || !count::fits(pasted, times) {
        return false;
    }
    // The session already holds these steps once: what typing them again records is dropped.
    let recorded = app.vim.repeat.change.steps.len();
    for _ in 0..times {
        fresh_pastes(app, &typed);
        insert(app, sep);
        for step in &typed {
            let exit = match step {
                Step::Key(key) => run(app, *key),
                Step::Paste(text) => {
                    paste(app, text);
                    false
                }
            };
            if exit {
                return true;
            }
        }
    }
    app.vim.repeat.change.steps.truncate(recorded);
    false
}

/// `.`: replay the last change, with `count` in place of its own when given. A command that fails stops the
/// replay, as in Vim, so the text of its Insert session is not run as Normal-mode commands. As in Vim, a replayed
/// `f`, `F`, `t` or `T` leaves the find that `;` and `,` repeat.
pub(super) fn dot(
    app: &mut App,
    count: Option<usize>,
    run: &mut dyn FnMut(&mut App, KeyEvent) -> bool,
) -> bool {
    let find = app.vim.find;
    let exit = replay_last(app, count, run);
    app.vim.find = find;
    exit
}

/// Replay the last change for `dot`.
fn replay_last(
    app: &mut App,
    count: Option<usize>,
    run: &mut dyn FnMut(&mut App, KeyEvent) -> bool,
) -> bool {
    let Some(change) = app.vim.repeat.last.clone() else {
        return false;
    };
    let digits = count
        .or(change.count)
        .map(|n| n.to_string())
        .unwrap_or_default();
    let digits = digits
        .chars()
        .map(|d| Step::Key(KeyEvent::new(KeyCode::Char(d), KeyModifiers::NONE)));
    let split = change.insert.unwrap_or(change.steps.len());
    let (command, typed) = change.steps.split_at(split);
    let command: Vec<_> = digits.chain(command.iter().cloned()).collect();
    if command.iter().any(|step| replay(app, step, run)) {
        return true;
    }
    if typed.is_empty() || app.vim.mode != Mode::Insert {
        return false;
    }
    fresh_pastes(app, typed);
    typed.iter().any(|step| replay(app, step, run))
}
