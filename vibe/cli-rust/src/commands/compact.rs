//! `/compact`: send `session/compact` and show a status indicator until it answers.

use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};

use super::reply::{self, Reply};
use super::submission::new_message_id;
use crate::app::{App, Status};
use crate::operation::Kind;
use crate::server::{method, Client, PublicSessionState};
use crate::session_state::Adopt;
use crate::transcript::local;

/// A compaction summarizes the whole history with the model; past this other commands run while it still waits.
const COMPACT_TIMEOUT: Duration = Duration::from_secs(10 * 60);

/// Start compaction, holding the prompts typed meanwhile when `holds_prompts`. Does
/// nothing while a turn is generating or if there is no conversation history.
pub fn start_compact(app: &mut App, client: &Arc<Client>, value: &str, holds_prompts: bool) {
    if matches!(app.session.status, Status::Generating { .. }) {
        local::add_command_error(
            &mut app.view.transcript,
            &new_message_id(),
            "Cannot compact while agent loop is processing. Please wait.",
        );
        return;
    }
    // Only server rows count as history; local rows are client notices.
    if app.view.transcript.lines().all(|entry| entry.local) {
        local::add_command_error(
            &mut app.view.transcript,
            &new_message_id(),
            "No conversation history to compact yet.",
        );
        return;
    }
    let extra = value
        .split_once(char::is_whitespace)
        .map(|(_, rest)| rest.trim().to_owned())
        .filter(|s| !s.is_empty())
        .unwrap_or_default();
    let Some((operation, tx)) = reply::begin(app, Kind::Compact { holds_prompts }) else {
        return;
    };
    let status_id = new_message_id();
    local::add_compact_status(&mut app.view.transcript, &status_id);
    let client = client.clone();
    let session_id = operation.session_id.clone();
    reply::spawn(operation, tx, COMPACT_TIMEOUT, async move {
        let params = json!({
            "sessionId": &session_id,
            "extraInstructions": extra,
        });
        match client.request(method::SESSION_COMPACT, params).await {
            Ok(result) => match result
                .get("state")
                .cloned()
                .and_then(|state| serde_json::from_value::<PublicSessionState>(state).ok())
            {
                Some(state) => Reply::Compacted {
                    state: Box::new(state),
                    status_id,
                },
                None => Reply::CompactError {
                    status_id,
                    error: "Compaction returned no state.".to_owned(),
                },
            },
            Err(error) => Reply::CompactError {
                status_id,
                error: error.to_string(),
            },
        }
    });
}

/// Adopt the session a compaction handed off to.
pub fn apply_compacted(app: &mut App, client: &Arc<Client>, state: &PublicSessionState) {
    // The side chats are about the same conversation, which only changed session.
    let side_chats = std::mem::take(&mut app.side_question);
    crate::session_state::adopt(app, client, state, Adopt::Handoff);
    app.side_question = side_chats;
    app.session.context_unmeasured = true;
    if app.session.session_log_enabled {
        app.session.session_persisted = true;
    }
}

/// Apply a `session/compacted` handoff. The bare `sessionId` fallback has no
/// state, so the replacement starts a fresh lineage.
pub fn apply_compacted_notification(app: &mut App, client: &Arc<Client>, params: &Value) {
    if let Some(state) = handoff_state(params) {
        return apply_compacted(app, client, &state);
    }
    let Some(id) = params["sessionId"].as_str().filter(|id| !id.is_empty()) else {
        return;
    };
    let side_chats = std::mem::take(&mut app.side_question);
    app.set_session_id(id.to_owned());
    app.side_question = side_chats;
    app.session.context_unmeasured = true;
    if app.session.session_log_enabled {
        app.session.session_persisted = true;
    }
    app.subagents.seed_snapshot(Vec::new());
    crate::subagents::refresh(app);
}

/// The replacement state a `session/compacted` or `session/contextCleared` handoff carries.
pub fn handoff_state(params: &Value) -> Option<PublicSessionState> {
    serde_json::from_value(params.get("state")?.clone()).ok()
}

/// Apply a successful manual `session/compact` response, then send the prompts that waited for it.
pub fn apply_manual_compacted(
    app: &mut App,
    client: &Arc<Client>,
    compacted_session_id: &str,
    state: PublicSessionState,
    status_id: &str,
) {
    // The session's queue survives its compaction; a handoff leaves it behind with the old session.
    let handoff = compacted_session_id != state.session.id;
    apply_compacted(app, client, &state);
    app.session.tokens = (0, app.session.tokens.1);
    app.subagents.main_tokens = app.session.tokens;
    local::settle_compact_status(&mut app.view.transcript, status_id, None);
    if !handoff {
        return super::compact_queue::release(app, client);
    }
    let held = drop_queue(app, client);
    crate::message_queue::requeue(app, client, held);
}

/// Settle a failed manual compaction, which never sees `session/compacted`, then send the prompts that waited for it.
pub fn apply_compact_error(app: &mut App, client: &Arc<Client>, status_id: &str, error: &str) {
    local::settle_compact_status(&mut app.view.transcript, status_id, Some(error));
    super::compact_queue::release(app, client);
}

/// Forget the queue the old session kept, rows too, and return the prompts it never accepted to enqueue again.
fn drop_queue(app: &mut App, client: &Arc<Client>) -> Vec<crate::message_queue::QueueItem> {
    crate::message_queue::abandon_edit_hold(app, client);
    let held = crate::message_queue::take_held(app);
    for item in app.queue.items.iter().chain(&held) {
        app.view.transcript.remove(&item.message_id);
    }
    app.queue.clear();
    held
}
