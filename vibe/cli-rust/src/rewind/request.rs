//! The rewind round-trips, answered on the main thread as a `rewind::Event`.

use std::sync::Arc;

use serde::Deserialize;
use serde_json::Value;

use super::summary::Refused;
use super::Event;
use crate::app::App;
use crate::operation::Operation;
use crate::server::{method, Client, PublicSessionState, RpcError};

/// Ask whether rewinding to `messages[index]` would restore files; the panel
/// opens on the answer.
pub(super) fn select(
    app: &mut App,
    client: &Arc<Client>,
    messages: &[(usize, String, crate::collapsed_pastes::Collapsed)],
    index: usize,
) {
    let Some((entry_index, entry_id, preview)) = messages.get(index).cloned() else {
        return;
    };
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let params = serde_json::json!({"sessionId": session_id, "entryId": entry_id});
        match client
            .request_err(method::SESSION_REWIND_READ, params)
            .await
        {
            Ok(result) => Event::Selected {
                entry_index,
                entry_id,
                preview,
                has_file_changes: result["hasFileChanges"] == true,
                has_earlier: result["hasEarlier"] == true,
            },
            Err(error) => Event::ReadFailed(error.message),
        }
    });
}

/// Send the rewind the panel chose once no turn runs, stopping background processes first when
/// asked.
pub(super) fn confirm(app: &mut App, client: &Arc<Client>, inplace: bool, stop_processes: bool) {
    if super::busy(app) {
        return super::wait_for_the_job(app, "rewind");
    }
    let Some(entry_id) = app.rewind.entry_id.clone() else {
        return;
    };
    let restore_files = app.rewind.restore_files;
    app.rewind.sending = rewind(
        app,
        client,
        entry_id,
        restore_files,
        inplace,
        stop_processes,
    );
}

/// Send a rewind to the user message `entry_id`, stopping background processes first when asked.
pub(super) fn rewind(
    app: &mut App,
    client: &Arc<Client>,
    entry_id: String,
    restore_files: bool,
    inplace: bool,
    stop_processes: bool,
) -> bool {
    let Some(session_id) = app.session.session_id.clone() else {
        return false;
    };
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let mut params = serde_json::json!({
            "sessionId": session_id.clone(),
            "entryId": entry_id.clone(),
            "restoreFiles": restore_files,
            "inplace": inplace,
        });
        if stop_processes {
            params["stopBackgroundProcesses"] = true.into();
        }
        match client.request_err(method::SESSION_REWIND, params).await {
            Ok(result) => done(result, entry_id, session_id, inplace),
            Err(error) => rewind_refused(error, entry_id, inplace, stop_processes),
        }
    });
    true
}

/// A refused rewind: the offer to stop the processes it names, or a failure once it stopped them.
fn rewind_refused(error: RpcError, entry_id: String, inplace: bool, stop_processes: bool) -> Event {
    match super::stop::running_commands(&error) {
        Some(commands) if !stop_processes => Event::ProcessesRunning {
            entry_id,
            inplace,
            commands,
            message: error.message,
        },
        _ => Event::Failed(error.message),
    }
}

/// Summarize one side of the highlighted message once no turn runs, with a status row until the
/// answer, stopping background processes first when asked.
pub(super) fn summarize(
    app: &mut App,
    client: &Arc<Client>,
    scope: super::summary::Scope,
    stop_processes: bool,
) {
    if super::busy(app) || app.operation.is_some() {
        return super::wait_for_the_job(app, "summarize");
    }
    let (Some(target), Some(session_id)) = (
        super::target::Target::highlighted(app),
        app.session.session_id.clone(),
    ) else {
        return;
    };
    let entry_id = target.entry_id.clone();
    let instructions = app.rewind.instructions.trim().to_owned();
    // What reopens the panel on a refusal for running processes.
    let refused = Refused {
        target,
        scope,
        instructions: app.rewind.instructions.clone(),
    };
    super::quit(app);
    // The panel stays shut until the answer, as for a rewind: it could send another cut.
    app.rewind.sending = true;
    // Prompts and commands wait, as for a compaction, until the history is cut.
    let Some(operation) = crate::operation::begin(app, crate::operation::Kind::Summarize) else {
        return;
    };
    let status_id = crate::commands::submission::new_message_id();
    crate::transcript::local::add_progress_status(
        &mut app.view.transcript,
        &status_id,
        "Summarizing conversation...",
    );
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let mut params = serde_json::json!({
            "sessionId": session_id.clone(),
            "entryId": entry_id,
            "scope": scope.wire(),
            "extraInstructions": instructions,
        });
        if stop_processes {
            params["stopBackgroundProcesses"] = true.into();
        }
        let state = match client
            .request_err(method::SESSION_REWIND_SUMMARIZE, params)
            .await
        {
            Ok(mut result) => {
                serde_json::from_value::<Box<PublicSessionState>>(result["state"].take())
                    .map_err(|_| "Summary returned no session state.".to_owned())
            }
            Err(error) => {
                return summary_refused(error, status_id, operation, refused, stop_processes);
            }
        };
        Event::Summarized {
            status_id,
            operation,
            scope,
            state,
        }
    });
}

/// A refused summary: the offer to stop the processes it names, or a failure once it stopped
/// them.
fn summary_refused(
    error: RpcError,
    status_id: String,
    operation: Operation,
    refused: Refused,
    stop_processes: bool,
) -> Event {
    match super::stop::running_commands(&error) {
        Some(commands) if !stop_processes => Event::SummaryProcessesRunning {
            status_id,
            operation,
            refused: Box::new(refused),
            commands,
            message: error.message,
        },
        _ => Event::Summarized {
            status_id,
            operation,
            scope: refused.scope,
            state: Err(error.message),
        },
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct RewindResponse {
    #[serde(default)]
    message: String,
    #[serde(default, deserialize_with = "crate::utils::json::lenient")]
    restore_errors: Vec<String>,
    state: Option<Box<PublicSessionState>>,
}

/// Read a `session/rewind` response into the event that applies it.
fn done(result: Value, entry_id: String, old_session_id: String, inplace: bool) -> Event {
    let Ok(RewindResponse {
        message,
        restore_errors,
        state: Some(state),
    }) = serde_json::from_value(result)
    else {
        return Event::Failed("Rewind returned no session state.".into());
    };
    Event::Done {
        entry_id,
        message,
        restore_errors,
        old_session_id,
        inplace,
        state,
    }
}

#[cfg(test)]
mod tests;
