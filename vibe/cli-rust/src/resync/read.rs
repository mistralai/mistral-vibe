//! Sending the session and runtime reads.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use serde::Deserialize;
use serde_json::json;

use super::gate::{release, take_held, take_set_aside};
use super::{runtime_changed, Event, Gate, READ_TIMEOUT};
use crate::app::App;
use crate::server::{method, Client, PublicSessionState, HISTORY_LIMIT};

/// Numbers each read, so the answer to one a later resync replaced is left alone.
static READS: AtomicU64 = AtomicU64::new(0);

pub(super) fn catch_up(app: &mut App, client: &Arc<Client>) {
    // Without a UI channel the read's answer would never land, and the gate never lift.
    let Some(session_id) = app
        .session
        .session_id
        .clone()
        .filter(|_| app.events.is_some())
    else {
        tracing::debug!("connection/resync with no session to read");
        release(app, client);
        return;
    };
    tracing::debug!(session_id, "connection/resync; reading the session again");
    start_read(app, client, session_id, 1);
    crate::artifacts::fetch(app, client);
}

/// Read the runtime again (config, stats, context window); it applies whenever it lands, like a
/// `runtime/updated`. Sent once the session read landed or was given up: a `session/statsUpdated`
/// that read covers is dropped, and this answer, read after it, carries its meter. A failed read
/// is sent once more: the config changes the dropped `runtime/updated` carried come only from it.
pub(super) fn read_runtime(app: &mut App, client: &Arc<Client>, session_id: String, attempt: u8) {
    let generation = runtime_changed(app);
    let stats = app.session.stats_generation;
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let params = json!({"sessionId": session_id});
        let answer =
            tokio::time::timeout(READ_TIMEOUT, client.request(method::RUNTIME_READ, params));
        let runtime = match answer.await {
            Ok(Ok(runtime)) => runtime,
            Ok(Err(error)) => {
                tracing::debug!(
                    error = format!("{error:#}"),
                    "runtime read after connection/resync failed"
                );
                serde_json::Value::Null
            }
            Err(_) => serde_json::Value::Null,
        };
        Event::Runtime {
            session_id,
            generation,
            stats,
            attempt,
            runtime,
        }
    });
}

pub(super) fn start_read(app: &mut App, client: &Arc<Client>, session_id: String, attempt: u8) {
    let read = READS.fetch_add(1, Ordering::Relaxed) + 1;
    // A read that replaces another keeps what the first one held, and its set-aside answer.
    let set_aside = take_set_aside(app, &session_id);
    let held = take_held(app);
    app.session.resync = Gate::Reading {
        session_id: session_id.clone(),
        attempt,
        read,
        held,
        lossy: false,
        set_aside,
    };
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        // With its turns, like a handoff: the goal follows whether the running turn is the user's.
        let params = json!({"sessionId": session_id, "history": {"limit": HISTORY_LIMIT}});
        let answer =
            tokio::time::timeout(READ_TIMEOUT, client.request(method::SESSION_READ, params));
        let state = match answer.await {
            Ok(Ok(value)) => PublicSessionState::deserialize(&value["state"])
                .map(Box::new)
                .map_err(|error| format!("invalid session state: {error}")),
            Ok(Err(error)) => Err(format!("{error:#}")),
            Err(_) => Err(format!("no answer within {}s", READ_TIMEOUT.as_secs())),
        };
        Event::Read {
            session_id,
            read,
            state,
        }
    });
}
