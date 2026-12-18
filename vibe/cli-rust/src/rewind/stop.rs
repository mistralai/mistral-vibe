//! A rewind or a summary refused while background processes run: list them and offer to stop
//! them to rewind or summarize.

use std::sync::Arc;

use super::request::summarize;
use super::summary::{Refused, Scope};
use super::{options, Event, Step};
use crate::app::App;
use crate::operation::Operation;
use crate::server::{Client, RpcError};

/// `data.reason` of a rewind, fork or summary refused for running processes
/// (`vibe/app_server/_harness_errors.py`).
const REASON: &str = "background_processes_running";

/// The refused rewind or summary the stop step re-sends once the processes are stopped.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PendingStop {
    /// A rewind, with its persistence choice.
    Rewind { inplace: bool },
    /// A summary of one side of the message.
    Summarize { scope: Scope },
}

/// The commands a refused rewind, fork or summary names in `data.details.processes`, or `None`
/// for any other refusal.
pub(super) fn running_commands(error: &RpcError) -> Option<Vec<String>> {
    let data = error.data.as_ref()?;
    if data["reason"] != REASON {
        return None;
    }
    let commands: Vec<String> = data["details"]["processes"]
        .as_array()?
        .iter()
        .filter_map(|process| process["command"].as_str())
        .map(str::to_owned)
        .collect();
    (!commands.is_empty()).then_some(commands)
}

/// Ask to stop `commands`, or show the refusal when the panel moved on from `entry_id`.
pub(super) fn ask(
    app: &mut App,
    client: &Arc<Client>,
    entry_id: &str,
    inplace: bool,
    commands: Vec<String>,
    message: String,
) {
    app.rewind.sending = false;
    if !app.rewind.open || app.rewind.entry_id.as_deref() != Some(entry_id) {
        return super::apply_event(app, client, Event::Failed(message));
    }
    app.rewind.step = Step::StopProcesses(PendingStop::Rewind { inplace });
    app.rewind.processes = commands;
    app.rewind.list.highlight(0);
}

/// Reopen the panel on the refused summary's message to ask to stop `commands`, dropping its
/// status row as a rewind shows none. When the user left the session or opened the panel
/// meanwhile, or a turn started, the summary fails on the refusal instead.
pub(super) fn ask_for_summary(
    app: &mut App,
    client: &Arc<Client>,
    status_id: String,
    operation: Operation,
    refused: Refused,
    commands: Vec<String>,
    message: String,
) {
    if !app.is_session(&operation.session_id) || app.rewind.open || super::busy(app) {
        let failed = Event::Summarized {
            status_id,
            operation,
            scope: refused.scope,
            state: Err(message),
        };
        return super::apply_event(app, client, failed);
    }
    crate::operation::finish(app, &operation);
    app.rewind.sending = false;
    app.view.transcript.remove(&status_id);
    let entry_index = refused.target.entry_index(app);
    refused.target.show(app, entry_index);
    app.rewind.instructions = refused.instructions;
    app.rewind.step = Step::StopProcesses(PendingStop::Summarize {
        scope: refused.scope,
    });
    app.rewind.processes = commands;
    app.rewind.list.highlight(0);
}

/// Re-send the refused rewind or summary, stopping the processes first.
pub(super) fn confirm(app: &mut App, client: &Arc<Client>, pending: PendingStop) {
    match pending {
        PendingStop::Rewind { inplace } => super::request::confirm(app, client, inplace, true),
        PendingStop::Summarize { scope } => summarize(app, client, scope, true),
    }
}

/// Back to the step that was refused, on the choice that was refused: the persistence step for
/// a rewind, the action step for a summary, its instructions kept.
pub(super) fn back(app: &mut App, pending: PendingStop) {
    app.rewind.processes.clear();
    match pending {
        PendingStop::Rewind { inplace } => {
            app.rewind.step = Step::Persistence;
            app.rewind.list.highlight(usize::from(!inplace));
        }
        PendingStop::Summarize { scope } => {
            app.rewind.step = Step::Action;
            let option = options(app)
                .iter()
                .position(|label| *label == scope.label());
            app.rewind.list.highlight(option.unwrap_or(0));
        }
    }
}
