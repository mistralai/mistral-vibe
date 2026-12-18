//! Replies of the session operations: one applies only while its operation is in flight on its session.

use std::future::Future;
use std::sync::Arc;
use std::time::Duration;

use tokio::sync::mpsc;

use super::{clear, compact, retry, CommandEvent};
use crate::app::{App, QueuedPrompt, Status};
use crate::operation::{self, Kind, Operation};
use crate::server::{Client, PublicSessionState};
use crate::transcript::local;

pub enum Reply {
    /// `session/history/clear` answered with the replacement session; the seed turn only starts once the new id is live.
    Cleared {
        state: Box<PublicSessionState>,
        /// The replaced session, when its log can be resumed.
        previous_session_id: Option<String>,
        seed: Option<QueuedPrompt>,
    },
    /// `session/history/clear` failed; the screen shows the kept conversation again.
    ClearFailed(String),
    /// `session/compact` answered with the replacement state.
    Compacted {
        state: Box<PublicSessionState>,
        status_id: String,
    },
    /// `session/compact` failed; settle the compact status in place.
    CompactError { status_id: String, error: String },
    /// The injected `/retry` `turn/start` was accepted; the operation lasts until `turn_id` starts.
    RetryStarted { turn_id: Option<String> },
    /// The `/retry` `turn/start` failed; clear the busy state and mount the error.
    RetryFailed { error: String },
    /// No answer yet past the deadline: other actions run again, and the answer still applies when it lands.
    Overdue,
}

/// Claim the in-flight slot for `kind`, with the channel its reply comes back on; `None` without a session.
pub(super) fn begin(app: &mut App, kind: Kind) -> Option<(Operation, mpsc::Sender<CommandEvent>)> {
    let tx = app.command_tx.clone()?;
    Some((operation::begin(app, kind)?, tx))
}

/// Run `task` off the main thread; past `limit` the operation turns overdue, and its reply still lands.
pub(super) fn spawn<Fut>(
    operation: Operation,
    tx: mpsc::Sender<CommandEvent>,
    limit: Duration,
    task: Fut,
) where
    Fut: Future<Output = Reply> + Send + 'static,
{
    crate::work::spawn(async move {
        tokio::pin!(task);
        let reply = match tokio::time::timeout(limit, &mut task).await {
            Ok(reply) => reply,
            Err(_) => {
                let overdue = CommandEvent::Operation {
                    operation: operation.clone(),
                    reply: Reply::Overdue,
                };
                crate::input::deliver(Some(tx.clone()), overdue).await;
                task.await
            }
        };
        crate::input::deliver(Some(tx), CommandEvent::Operation { operation, reply }).await;
    });
}

/// Apply the reply of `operation`, ending it; a reply for a session no longer attached is dropped.
pub fn apply(app: &mut App, client: &Arc<Client>, operation: Operation, reply: Reply) {
    let id = format!("rs-command-{}", app.view.transcript.revision());
    let reply = match reply {
        Reply::RetryStarted { turn_id } => return operation::await_turn(app, &operation, turn_id),
        // A turn that started meanwhile may have ended the operation: the failure still shows, unless newer work runs.
        Reply::RetryFailed { error } => {
            let attached = app.session.session_id.as_deref() == Some(operation.session_id.as_str());
            let live = operation::finish(app, &operation);
            if live || (attached && app.operation.is_none()) {
                retry_failed(app, id, &error);
            }
            return;
        }
        // The event loop then runs the actions this operation held back.
        Reply::Overdue => return operation::overdue(app, &operation),
        reply => reply,
    };
    if !operation::finish(app, &operation) {
        return;
    }
    match reply {
        Reply::Cleared {
            state,
            previous_session_id,
            seed,
        } => {
            clear::confirmed(app, client, &state, previous_session_id.as_deref());
            if let Some(seed) = seed {
                clear::start_seed_turn(app, client, state.session.id, seed);
            }
        }
        Reply::ClearFailed(text) => {
            let text = match clear::failed(app, client) {
                Some(seed) => format!("{text}\n\nYour prompt was not sent: {seed}"),
                None => text,
            };
            local::add_command_error(&mut app.view.transcript, &id, &text);
        }
        Reply::Compacted { state, status_id } => {
            let session_id = &operation.session_id;
            compact::apply_manual_compacted(app, client, session_id, *state, &status_id);
        }
        Reply::CompactError { status_id, error } => {
            compact::apply_compact_error(app, client, &status_id, &error);
        }
        Reply::RetryStarted { .. } | Reply::RetryFailed { .. } | Reply::Overdue => {}
    }
}

/// No `turn/completed` will arrive for a retry that never started: clear the busy state.
fn retry_failed(app: &mut App, id: String, error: &str) {
    if app.session.active_turn_id.is_none() {
        app.set_status(Status::Ready);
        crate::thinking_picker::turn_ended(app);
    }
    // The interrupted retry never started, so no later turn inherits its interrupt.
    if app.queue.cancelled == Some(crate::message_queue::Cancel::Unqueued) {
        app.queue.cancelled = None;
    }
    crate::rewind::give_up_take_back(app);
    local::add_command_error(&mut app.view.transcript, &id, error);
    // The rows the failed attempt left survive; re-offer /retry.
    retry::offer(app, None, Some(id));
    app.terminal_notifier.set_error_message(error);
    app.terminal_notifier
        .remember_completion(crate::program_status::ProgramState::Error);
}
