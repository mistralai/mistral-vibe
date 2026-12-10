//! Rewind mode: pick an earlier user message or goal start, then rewind the session to it.

mod done;
mod older;
mod request;
mod stop;
pub mod summary;
mod target;
mod unanswered;

use std::sync::Arc;
use std::time::Duration;

use crate::clock::UiInstant;

use crossterm::event::{KeyCode, KeyEvent};

use crate::app::{App, Severity, Status};
use crate::collapsed_pastes::Collapsed;
use crate::commands::submission::new_message_id;
use crate::server::{Client, PublicSessionState};
use crate::transcript::local;
use done::apply_done;
pub use older::page_landed;
use request::{confirm, select, summarize};
pub use stop::PendingStop;
use target::Target;
pub use unanswered::{give_up_take_back, take_back_on_interrupt, turn_settled};

/// Window in which a second Escape clears the input or enters rewind mode.
pub const DOUBLE_ESC_DELAY: Duration = Duration::from_millis(500);

/// Whether an Escape at `now` completes a double Escape armed at `last`.
pub fn is_double_escape(last: Option<UiInstant>, now: UiInstant) -> bool {
    last.is_some_and(|at| now.duration_since(at) < DOUBLE_ESC_DELAY)
}

/// The option sets the panel walks through.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Step {
    #[default]
    Action,
    Persistence,
    /// The rewind or summary was refused while background processes run: offer to stop them.
    StopProcesses(PendingStop),
}

/// A server answer for the rewind flow, applied on the main thread.
pub enum Event {
    /// `session/rewind/read` answered for the message being highlighted.
    Selected {
        entry_index: usize,
        entry_id: String,
        preview: Collapsed,
        has_file_changes: bool,
        has_earlier: bool,
    },
    /// `session/rewind` answered: the session now starts before the message.
    Done {
        entry_id: String,
        message: String,
        restore_errors: Vec<String>,
        old_session_id: String,
        inplace: bool,
        state: Box<PublicSessionState>,
    },
    /// `session/rewind` refused while the session's background processes run.
    ProcessesRunning {
        entry_id: String,
        inplace: bool,
        commands: Vec<String>,
        message: String,
    },
    /// `session/rewind` failed.
    Failed(String),
    /// `session/rewind/read` failed: the highlight stays where it was.
    ReadFailed(String),
    /// `session/rewind/summarize` refused while the session's background processes run.
    SummaryProcessesRunning {
        status_id: String,
        old_session_id: String,
        refused: Box<summary::Refused>,
        commands: Vec<String>,
        message: String,
    },
    /// `session/rewind/summarize` answered: the state after the summary, or why it failed.
    Summarized {
        status_id: String,
        old_session_id: String,
        scope: summary::Scope,
        state: Result<Box<PublicSessionState>, String>,
    },
}

/// `/rewind`: like [`start`], but says so when there is no message to rewind to.
pub fn command(app: &mut App, client: &Arc<Client>) {
    if app.view.transcript.rewind_targets().is_empty() {
        let text = "No message to rewind to.";
        return local::add_command_warning(&mut app.view.transcript, &new_message_id(), text);
    }
    start(app, client);
}

/// `/rewind`, or Escape twice on an empty input: highlight the last user message.
pub fn start(app: &mut App, client: &Arc<Client>) {
    prev(app, client);
}

/// Move the highlight to the previous user message, entering rewind mode when
/// none is highlighted yet.
pub fn prev(app: &mut App, client: &Arc<Client>) {
    // An interrupt taking its prompt back already rewinds; a second Escape must not open the panel.
    if busy(app) {
        return;
    }
    if app.rewind.sending {
        return wait_for_the_rewind(app);
    }
    let messages = app.view.transcript.rewind_targets();
    // No message loaded yet, or the first one loaded: page older history in and move on once it lands.
    let index = match current_index(app, &messages) {
        None if messages.is_empty() => return older::page(app, false),
        None => messages.len() - 1,
        Some(0) => return older::page(app, true),
        Some(index) => index - 1,
    };
    select(app, client, &messages, index);
}

/// Open rewind mode on the user message `entry_id`, under `prev`'s gates.
pub fn select_entry(app: &mut App, client: &Arc<Client>, entry_id: &str) {
    if busy(app) {
        return wait_for_the_job(app, "rewind");
    }
    if app.rewind.sending {
        return wait_for_the_rewind(app);
    }
    let messages = app.view.transcript.rewind_targets();
    if let Some(index) = messages.iter().position(|(_, id, _)| id == entry_id) {
        select(app, client, &messages, index);
    }
}

/// Whether a turn runs or an interrupt takes its prompt back: the panel neither opens nor
/// sends a rewind or a summary meanwhile.
fn busy(app: &App) -> bool {
    matches!(app.session.status, Status::Generating { .. }) || app.session.taking_back
}

/// Say that the current job must finish before the panel can `action`.
fn wait_for_the_job(app: &mut App, action: &str) {
    let text = format!("Wait for the current job to finish to {action}.");
    crate::ui::notice::show(app, Severity::Warning, &text, 4);
}

/// The panel stays shut until the rewind it sent answers, even after `q`: it could send that rewind again.
fn wait_for_the_rewind(app: &mut App) {
    let text = "Wait for the rewind to finish.";
    crate::ui::notice::show(app, Severity::Warning, text, 4);
}

/// Move the highlight to the next user message.
pub fn next(app: &mut App, client: &Arc<Client>) {
    if !app.rewind.open {
        return;
    }
    let messages = app.view.transcript.rewind_targets();
    let Some(index) = current_index(app, &messages) else {
        return;
    };
    if index + 1 >= messages.len() {
        return;
    }
    select(app, client, &messages, index + 1);
}

/// Leave rewind mode, restoring the input box.
pub fn quit(app: &mut App) {
    app.rewind.open = false;
    app.rewind.older = false;
    app.rewind.entry_id = None;
    app.rewind.preview = Collapsed::default();
    app.rewind.step = Step::Action;
    app.rewind.restore_files = false;
    app.rewind.processes.clear();
    app.rewind.list.highlight(0);
    app.rewind.instructions.clear();
}

/// The panel owns keys while open.
pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    // While a rewind is on its way, only `q` leaves: anything else could send another rewind.
    if app.rewind.sending && key.code != KeyCode::Char('q') {
        return;
    }
    if summary::edit_instructions(app, &key) {
        return;
    }
    match key.code {
        // Escape backs out of the persistence step and the stop offer, else it walks further back.
        KeyCode::Esc => match app.rewind.step {
            Step::Action => prev(app, client),
            Step::Persistence => reset_to_action(app),
            Step::StopProcesses(pending) => stop::back(app, pending),
        },
        // The stop offer stays on the refused message: Escape backs out of it instead.
        KeyCode::Left | KeyCode::Right if matches!(app.rewind.step, Step::StopProcesses(_)) => {}
        KeyCode::Left => prev(app, client),
        KeyCode::Right => next(app, client),
        KeyCode::Up | KeyCode::Char('k') => navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => navigate(app, true),
        KeyCode::Enter => choose(app, client, app.rewind.list.selected()),
        KeyCode::Char('q') => quit(app),
        _ => {
            if let Some(option) = crate::list_nav::digit(&key, options(app).len()) {
                choose(app, client, option);
            }
        }
    }
}

/// Labels of the current step, in order.
pub fn options(app: &App) -> Vec<&'static str> {
    match app.rewind.step {
        Step::Action if app.rewind.has_file_changes => [
            "Edit & restore files to this point",
            "Edit without restoring files",
        ]
        .into_iter()
        .chain(summary::labels(app))
        .collect(),
        Step::Action => std::iter::once("Edit message from here")
            .chain(summary::labels(app))
            .collect(),
        Step::Persistence => vec!["Keep in current session", "Fork to a new session"],
        Step::StopProcesses(PendingStop::Rewind { .. }) => vec!["Stop them and rewind"],
        Step::StopProcesses(PendingStop::Summarize { .. }) => vec!["Stop them and summarize"],
    }
}

/// Move the highlight one option up/down, wrapping.
fn navigate(app: &mut App, down: bool) {
    let count = options(app).len();
    app.rewind.list.step(down, count, true, |_| true);
}

/// Act on an option: the action step arms the restore choice and advances, the
/// persistence step confirms the rewind.
fn choose(app: &mut App, client: &Arc<Client>, option: usize) {
    if option >= options(app).len() {
        return;
    }
    app.rewind.list.highlight(option);
    if let Some(scope) = summary::scope_of(app, options(app)[option]) {
        return summarize(app, client, scope, false);
    }
    match app.rewind.step {
        Step::Action => {
            app.rewind.restore_files = app.rewind.has_file_changes && option == 0;
            app.rewind.step = Step::Persistence;
            app.rewind.list.highlight(0);
        }
        Step::Persistence => confirm(app, client, option == 0, false),
        Step::StopProcesses(pending) => stop::confirm(app, client, pending),
    }
}

fn reset_to_action(app: &mut App) {
    app.rewind.step = Step::Action;
    app.rewind.restore_files = false;
    app.rewind.list.highlight(0);
}

/// Index of the highlighted message in the rewindable list.
fn current_index(app: &App, messages: &[(usize, String, Collapsed)]) -> Option<usize> {
    let entry_id = app.rewind.entry_id.as_deref()?;
    messages.iter().position(|(_, id, _)| id == entry_id)
}

/// Apply a server answer on the main thread.
pub fn apply_event(app: &mut App, event: Event) {
    match event {
        // A highlight answered late must not pull the panel off the stop offer or a rewind on its way.
        Event::Selected { .. }
            if app.rewind.sending || matches!(app.rewind.step, Step::StopProcesses(_)) => {}
        Event::Selected {
            entry_index,
            entry_id,
            preview,
            has_file_changes,
            has_earlier,
        } => {
            // A new message resets the flow, like a freshly opened panel.
            let target = Target {
                entry_id,
                preview,
                has_file_changes,
                has_earlier,
            };
            target.show(app, Some(entry_index));
            app.rewind.instructions.clear();
            reset_to_action(app);
        }
        // The user left the session meanwhile: its rewind must not pull it back.
        Event::Done { old_session_id, .. } if !app.is_session(&old_session_id) => {
            app.rewind.sending = false;
        }
        Event::Done {
            entry_id,
            message,
            restore_errors,
            old_session_id,
            inplace,
            state,
        } => {
            app.rewind.sending = false;
            apply_done(
                app,
                &entry_id,
                message,
                restore_errors,
                old_session_id,
                inplace,
                *state,
            );
        }
        Event::Summarized {
            status_id,
            old_session_id,
            scope,
            state,
        } => summary::apply(app, &status_id, old_session_id, scope, state),
        Event::ProcessesRunning {
            entry_id,
            inplace,
            commands,
            message,
        } => stop::ask(app, &entry_id, inplace, commands, message),
        Event::SummaryProcessesRunning {
            status_id,
            old_session_id,
            refused,
            commands,
            message,
        } => stop::ask_for_summary(app, status_id, old_session_id, *refused, commands, message),
        Event::Failed(message) => {
            app.rewind.sending = false;
            unanswered::take_back_failed(app);
            crate::notices::inline(app, Severity::Error, &message);
            if app.rewind.entry_id.is_none() {
                quit(app);
            }
        }
        Event::ReadFailed(message) => {
            crate::notices::inline(app, Severity::Error, &message);
            if app.rewind.entry_id.is_none() {
                quit(app);
            }
        }
    }
}

#[cfg(test)]
mod tests;
