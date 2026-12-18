//! Actions that cannot run yet, in the order the user typed them: one list, one flush.

use std::sync::Arc;

use tokio::sync::mpsc;

use super::{compact_queue, gate, parse, shell, submission};
use crate::app::{App, Severity, Status};
use crate::config;
use crate::server::Client;

/// Most actions waiting at once; past it a submission is refused and stays in the input.
pub const CAP: usize = 8;

/// Shown when the list is full.
pub const FULL: &str = "Too many actions are waiting — wait for them to run first.";

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Waiting {
    /// A slash command, as typed, until its gate opens.
    Command(String),
    /// A `!` command typed while the session was starting.
    Shell(String),
    /// A `/compact` queued behind a turn: a queued row, and a barrier for the prompts typed after it.
    /// `kept` while it waits for the turn Enter or Tab interrupted to end, whatever way it ends.
    Compact { command: String, kept: bool },
}

/// Append `action`; false when the list is full.
pub fn push(app: &mut App, action: Waiting) -> bool {
    if app.waiting.len() >= CAP {
        return false;
    }
    app.waiting.push_back(action);
    true
}

/// The first waiting slash command: the queue header names it and Esc cancels it.
pub fn next_command(app: &App) -> Option<&str> {
    app.waiting.iter().find_map(|action| match action {
        Waiting::Command(value) => Some(value.as_str()),
        _ => None,
    })
}

/// Esc: drop the first waiting slash command, saying which and what the next Esc does.
pub fn cancel_command(app: &mut App) {
    let Some(Waiting::Command(cancelled)) = take_command(app) else {
        return;
    };
    let next = match next_command(app) {
        Some(next) => format!(" · Esc again to cancel {next}"),
        None if matches!(app.session.status, Status::Generating { .. }) => {
            " · Esc again to interrupt".to_owned()
        }
        None => String::new(),
    };
    let text = format!("Cancelled {cancelled}{next}");
    crate::ui::notice::show(app, Severity::Information, &text, 3);
}

fn take_command(app: &mut App) -> Option<Waiting> {
    let first = app
        .waiting
        .iter()
        .position(|action| matches!(action, Waiting::Command(_)))?;
    app.waiting.remove(first)
}

pub fn has_shell(app: &App) -> bool {
    app.waiting
        .iter()
        .any(|action| matches!(action, Waiting::Shell(_)))
}

pub fn has_compact(app: &App) -> bool {
    app.waiting
        .iter()
        .any(|action| matches!(action, Waiting::Compact { .. }))
}

/// Whether the queued `/compact` was kept through an interrupt whose turn has not ended yet.
pub fn compact_kept(app: &App) -> bool {
    app.waiting
        .iter()
        .any(|action| matches!(action, Waiting::Compact { kept: true, .. }))
}

/// Set whether the queued `/compact` is kept through an interrupt; true when that changed it.
pub(super) fn keep_compact(app: &mut App, keep: bool) -> bool {
    app.waiting.iter_mut().any(|action| match action {
        Waiting::Compact { kept, .. } if *kept != keep => {
            *kept = keep;
            true
        }
        _ => false,
    })
}

/// Drop the queued `/compact`; true when one waited.
pub(super) fn take_compact(app: &mut App) -> bool {
    let before = app.waiting.len();
    app.waiting
        .retain(|action| !matches!(action, Waiting::Compact { .. }));
    app.waiting.len() != before
}

/// Run the waiting actions from the oldest while their gates let them; true when one ran. The event loop calls it after every event.
pub fn flush(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
) -> bool {
    // The startup page has not picked the session they run on yet.
    if app.session.held_for_picker {
        return false;
    }
    let mut ran = false;
    while let Some(next) = app.waiting.front() {
        let runs = match next {
            Waiting::Command(value) => {
                parse(value).is_none_or(|command| gate::command(app, command).is_none())
            }
            Waiting::Shell(_) => gate::shell(app).is_none() && shell::can_start(app),
            Waiting::Compact { .. } => compact_queue::can_start(app),
        };
        let Some(action) = runs.then(|| app.waiting.pop_front()).flatten() else {
            break;
        };
        run(app, client, config_tx, action);
        ran = true;
    }
    ran
}

/// Tab: run the first waiting command now, interrupting the turn it waits for; the server holds the queued prompts,
/// and a queued `/compact` stays.
pub fn run_now(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
) -> bool {
    if !gate::tab_runs(app) {
        return false;
    }
    let Some(action) = take_command(app) else {
        return false;
    };
    if matches!(app.session.status, Status::Generating { .. }) {
        submission::interrupt_to_run_now(app, client, "interrupt_to_run_command");
    }
    run(app, client, config_tx, action);
    true
}

fn run(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
    action: Waiting,
) {
    match action {
        Waiting::Command(value) => {
            if let Some(command) = parse(&value) {
                submission::replay(app, client, config_tx, command, &value);
            }
        }
        Waiting::Shell(command) => shell::start(app, client, command),
        Waiting::Compact { command, .. } => compact_queue::start(app, client, &command),
    }
}
