//! `/clear`: wipe the conversation at once, adopt the new session once the server
//! confirms, and put the conversation back if it refuses.

use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};

use super::reply::{self, Reply};
use super::submission::new_message_id;
use crate::app::{App, QueuedPrompt, ScrollState};
use crate::message_queue;
use crate::operation::Kind;
use crate::server::deadline::REQUEST_TIMEOUT;
use crate::server::{method, Client, PublicSessionState};
use crate::session_exit::is_resumable;
use crate::session_state::Adopt;
use crate::transcript::{local, Snapshot};

/// Bound on the pre-clear `session/log/read`; past it the notice omits the previous session.
const PREVIOUS_SESSION_READ_TIMEOUT: Duration = Duration::from_millis(500);

/// The prompt `/clear <prompt>` seeds the fresh session with. It skips prompt
/// preparation, so an `[Image #N]` placeholder goes as the `@path` mention the
/// server resolves itself.
pub fn seed(app: &App, value: &str) -> Option<QueuedPrompt> {
    let prompt = value.split_once(char::is_whitespace)?.1.trim();
    (!prompt.is_empty()).then(|| QueuedPrompt {
        message_id: new_message_id(),
        text: app.chat_input.pasted_images.with_paths(prompt),
    })
}

/// A `/clear` in flight: the screen already shows the new conversation.
pub struct Clearing {
    /// The conversation shown before the clear, back at once if the server refuses it.
    previous: Snapshot,
    scroll: ScrollState,
    /// The session being replaced: its events stay off the new conversation.
    session_id: String,
    status_id: String,
    /// The `/clear <prompt>` text, back in the composer if the clear fails.
    seed: Option<String>,
}

/// Whether a `/clear` waits on the server: the session it replaces takes no input meanwhile.
pub fn in_flight(app: &App) -> bool {
    app.clearing.is_some()
}

/// Whether the `/clear` in flight holds commands and the Sessions page back: past its deadline it no longer does.
pub fn blocks(app: &App) -> bool {
    in_flight(app) && crate::operation::blocks(app)
}

/// Whether a prompt typed now cannot wait in the deferred slot: the seed turn
/// starts on its own once the clear lands, and a prompt sent beside it could race it.
pub fn refuses_prompts(app: &App) -> bool {
    app.clearing
        .as_ref()
        .is_some_and(|clearing| clearing.seed.is_some())
}

/// Whether `session_id` is the session a `/clear` in flight replaces: its events
/// stay off the new conversation, and a refused clear reads it again.
pub fn replaces(app: &App, session_id: &str) -> bool {
    app.clearing
        .as_ref()
        .is_some_and(|clearing| clearing.session_id == session_id)
}

pub(super) fn clear_history(app: &mut App, client: &Arc<Client>, value: &str) {
    let seed = seed(app, value);
    let Some((operation, tx)) = reply::begin(app, Kind::Clear) else {
        return;
    };
    let session_id = operation.session_id.clone();
    start(app, &session_id, seed.as_ref());
    let client = client.clone();
    reply::spawn(operation, tx, REQUEST_TIMEOUT, async move {
        // Read before the clear: the server drops the old session once it is replaced.
        let previous_session_id = is_resumable(&client, &session_id, PREVIOUS_SESSION_READ_TIMEOUT)
            .await
            .then(|| session_id.clone());
        let params = json!({ "sessionId": session_id });
        match client
            .request_err(method::SESSION_HISTORY_CLEAR, params)
            .await
        {
            Ok(result) => cleared(result, previous_session_id, seed),
            Err(error) => Reply::ClearFailed(format!("Failed to clear history: {}", error.message)),
        }
    });
}

/// Read a `session/history/clear` response: the server replaced the session, so
/// the client has to adopt the new id or every later prompt is rejected.
pub fn cleared(
    result: Value,
    previous_session_id: Option<String>,
    seed: Option<QueuedPrompt>,
) -> Reply {
    match result
        .get("state")
        .cloned()
        .and_then(|state| serde_json::from_value::<PublicSessionState>(state).ok())
    {
        Some(mut state) => {
            drop_carried_history(&mut state);
            Reply::Cleared {
                state: Box::new(state),
                previous_session_id,
                seed,
            }
        }
        None => Reply::ClearFailed("Clearing the history returned no session state.".to_owned()),
    }
}

/// The server carries the old conversation over before a `clear` checkpoint; the new one shows only what follows it.
fn drop_carried_history(state: &mut PublicSessionState) {
    let Some(history) = state.history.as_mut() else {
        return;
    };
    if let Some(checkpoint) = history
        .iter()
        .rposition(|entry| entry["type"] == "checkpoint" && entry["kind"] == "clear")
    {
        history.drain(..=checkpoint);
    }
}

/// Show the new conversation before the server answers; `failed` shows the kept
/// session again.
/// Only the conversation is optimistic: the session state (context gauge, todos,
/// goal, subagents) resets when the server confirms, and the replaced session's
/// events are dropped meanwhile.
fn start(app: &mut App, session_id: &str, seed: Option<&QueuedPrompt>) {
    crate::rewind::cancel_older(app);
    let previous = app.view.transcript.snapshot();
    let scroll = app.view.scroll_state();
    app.view.transcript.clear();
    crate::transcript_search::reset(app);
    app.view.transcript_cache.invalidate_layout();
    app.view.to_bottom();
    let status_id = format!("rs-clear-{}", app.view.transcript.revision());
    local::add_command_status(
        &mut app.view.transcript,
        &status_id,
        &new_conversation_text(None),
    );
    if let Some(seed) = seed {
        local::add_message(
            &mut app.view.transcript,
            &seed.message_id,
            "user",
            &seed.text,
        );
    }
    // The server can take seconds to close the old session: the input waits, visibly.
    app.begin_command_loading(crate::ui::loading::CLEARING_STATUS);
    app.clearing = Some(Clearing {
        previous,
        scroll,
        session_id: session_id.to_owned(),
        status_id,
        seed: seed.map(|seed| seed.text.clone()),
    });
}

/// The server refused the clear and kept the session: its conversation comes back
/// at once, then is read again from the server for the events dropped meanwhile,
/// and a prompt typed meanwhile goes to it. Returns the seed prompt when the
/// composer, holding a newer draft, could not take it back.
pub fn failed(app: &mut App, client: &Arc<Client>) -> Option<String> {
    let clearing = app.clearing.take()?;
    app.view.transcript.restore(clearing.previous);
    app.view.restore_scroll(clearing.scroll);
    app.view.transcript_cache.invalidate_layout();
    crate::transcript_search::reset(app);
    end_loader(app);
    crate::resync::read_session_again(app, client);
    message_queue::flush_deferred(app, client);
    let seed = clearing.seed?;
    if !app.chat_input.full_text().is_empty() {
        return Some(seed);
    }
    app.chat_input.load_full_text(seed);
    None
}

/// Adopt the new session, name the replaced one in the notice `start` mounted
/// when it can be resumed, then send the prompt typed meanwhile to the new session.
pub fn confirmed(
    app: &mut App,
    client: &Arc<Client>,
    state: &PublicSessionState,
    previous_session_id: Option<&str>,
) {
    // Resetting the old session's queue must not drop the prompt waiting for the new one.
    let deferred = app.queue.deferred_prompt.take();
    apply_cleared(app, client, state);
    app.queue.deferred_prompt = deferred;
    let Some(clearing) = app.clearing.take() else {
        return;
    };
    end_loader(app);
    // A connection resync deferred during the clear reads the new session now.
    crate::resync::run_deferred(app, client);
    if previous_session_id.is_some() {
        local::set_text(
            &mut app.view.transcript,
            &clearing.status_id,
            &new_conversation_text(previous_session_id),
        );
    }
    message_queue::flush_deferred(app, client);
}

/// Other command events leave the loader to the clear; it goes once the clear settles.
fn end_loader(app: &mut App) {
    if app.session.shell_operation_id.is_none() {
        app.view.command_loading = false;
    }
}

/// Adopt the session `session/history/clear` created, on the main thread; the screen was wiped by `start`.
pub fn apply_cleared(app: &mut App, client: &Arc<Client>, state: &PublicSessionState) {
    crate::notices::clear(app);
    app.user_hints.clear_working();
    app.terminal_notifier.set_default_title("");
    crate::session_state::adopt(app, client, state, Adopt::Replace);
    app.set_active_turn(None);
    crate::thinking_picker::turn_ended(app);
    // Reset the usage baseline on the clear adopt, falling back to the
    // stats still held when the fresh state carries no usage.
    let usage = state.session.token_usage;
    let baseline = usage.unwrap_or_else(|| crate::session_exit::current_usage(app));
    app.session.usage_baseline = Some(baseline);
    app.session.tokens = (0, app.session.tokens.1);
    app.session.context_unmeasured = false;
    app.session.context_reading = 0;
    app.subagents.main_tokens = app.session.tokens;
}

/// The `/clear` notice, naming the previous session when it can be resumed.
pub fn new_conversation_text(previous_session_id: Option<&str>) -> String {
    let Some(previous) = previous_session_id else {
        return "New conversation started.".to_owned();
    };
    format!(
        "New conversation started.\n\nPrevious session: `{previous}`\n\
         To resume it later, run: `vibe --resume {previous}`"
    )
}

/// Send the prompt that came with `/clear <prompt>`, once the new id is live.
pub fn start_seed_turn(app: &App, client: &Arc<Client>, session_id: String, seed: QueuedPrompt) {
    let client = client.clone();
    let telemetry = app.telemetry_tx.clone();
    crate::work::spawn(async move {
        super::submission::start_turn(client, session_id, seed, telemetry).await;
    });
}
