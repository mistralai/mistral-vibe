//! The rewind flow's server answers and their dispatch on the main thread.

use std::sync::Arc;

use super::done::apply_done;
use super::target::Target;
use super::{quit, reset_to_action, stop, summary, unanswered, Step};
use crate::app::{App, Severity};
use crate::collapsed_pastes::Collapsed;
use crate::operation::Operation;
use crate::server::{Client, PublicSessionState};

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
        operation: Operation,
        refused: Box<summary::Refused>,
        commands: Vec<String>,
        message: String,
    },
    /// `session/rewind/summarize` answered: the state after the summary, or why it failed.
    Summarized {
        status_id: String,
        operation: Operation,
        scope: summary::Scope,
        state: Result<Box<PublicSessionState>, String>,
    },
}

/// Apply a server answer on the main thread.
pub fn apply_event(app: &mut App, client: &Arc<Client>, event: Event) {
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
            inplace,
            state,
            ..
        } => {
            app.rewind.sending = false;
            apply_done(
                app,
                client,
                &entry_id,
                message,
                restore_errors,
                inplace,
                *state,
            );
        }
        Event::Summarized {
            status_id,
            operation,
            scope,
            state,
        } => summary::apply(app, client, &status_id, &operation, scope, state),
        Event::ProcessesRunning {
            entry_id,
            inplace,
            commands,
            message,
        } => stop::ask(app, client, &entry_id, inplace, commands, message),
        Event::SummaryProcessesRunning {
            status_id,
            operation,
            refused,
            commands,
            message,
        } => stop::ask_for_summary(
            app, client, status_id, operation, *refused, commands, message,
        ),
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
