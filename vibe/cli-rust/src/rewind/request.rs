//! The rewind round-trips, answered on the main thread as a `rewind::Event`.

use std::sync::Arc;

use serde::Deserialize;
use serde_json::Value;

use super::Event;
use crate::app::App;
use crate::server::{method, Client, PublicSessionState};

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

/// Send the rewind the panel chose.
pub(super) fn confirm(app: &mut App, client: &Arc<Client>, inplace: bool) {
    let Some(entry_id) = app.rewind.entry_id.clone() else {
        return;
    };
    let restore_files = app.rewind.restore_files;
    app.rewind.sending = rewind(app, client, entry_id, restore_files, inplace, false);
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
            Err(error) => match super::stop::running_commands(&error) {
                Some(commands) => Event::ProcessesRunning {
                    entry_id,
                    inplace,
                    commands,
                    message: error.message,
                },
                None => Event::Failed(error.message),
            },
        }
    });
    true
}

/// Summarize one side of the highlighted message, with a status row until the answer.
pub(super) fn summarize(app: &mut App, client: &Arc<Client>, scope: super::summary::Scope) {
    let (Some(entry_id), Some(session_id)) =
        (app.rewind.entry_id.clone(), app.session.session_id.clone())
    else {
        return;
    };
    let instructions = app.rewind.instructions.trim().to_owned();
    super::quit(app);
    // The panel stays shut until the answer, as for a rewind: it could send another cut.
    app.rewind.sending = true;
    // Prompts and commands wait, as for a compaction, until the history is cut.
    app.compacting = true;
    let status_id = crate::commands::submission::new_message_id();
    crate::transcript::local::add_progress_status(
        &mut app.view.transcript,
        &status_id,
        "Summarizing conversation...",
    );
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let params = serde_json::json!({
            "sessionId": session_id.clone(),
            "entryId": entry_id,
            "scope": scope.wire(),
            "extraInstructions": instructions,
        });
        let state = client
            .request_err(method::SESSION_REWIND_SUMMARIZE, params)
            .await
            .map_err(|error| error.message)
            .and_then(|mut result| {
                serde_json::from_value::<Box<PublicSessionState>>(result["state"].take())
                    .map_err(|_| "Summary returned no session state.".to_owned())
            });
        Event::Summarized {
            status_id,
            old_session_id: session_id,
            scope,
            state,
        }
    });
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
