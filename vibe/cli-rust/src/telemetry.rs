//! Client-side event recording.

use std::collections::BTreeMap;
use std::sync::Arc;

use serde_json::{json, Value};
use tokio::sync::mpsc::error::TrySendError;

use crate::app::App;
use crate::server::{method, Client, TelemetryRecordParams};

pub mod environment;
pub mod event;
pub mod install;
mod mentions;

pub use mentions::{
    at_mention_inserted, mention_properties, record_mentions, with_plugin_mentions,
};

/// Queued events awaiting the event loop. Overflow drops the emission attempt:
/// telemetry must never stall the UI thread or grow without bound.
pub const TELEMETRY_CHANNEL_CAP: usize = 64;

pub type TelemetrySender = tokio::sync::mpsc::Sender<TelemetryEvent>;

pub struct TelemetryEvent {
    pub name: &'static str,
    pub properties: BTreeMap<String, Value>,
}

/// Queue one event. Consent, base metadata and delivery are all server-owned,
/// so a failure here is never surfaced to the user.
pub fn record(app: &App, name: &'static str, properties: BTreeMap<String, Value>) {
    enqueue(app.telemetry_tx.as_ref(), name, properties);
}

/// `record` for async effects, which hold a clone of the sender instead of the app.
pub fn enqueue(
    tx: Option<&TelemetrySender>,
    name: &'static str,
    properties: BTreeMap<String, Value>,
) {
    let Some(tx) = tx else {
        return;
    };
    if let Err(error) = tx.try_send(TelemetryEvent { name, properties }) {
        match error {
            TrySendError::Full(_) => {
                tracing::warn!(name, "telemetry queue full; dropping event");
            }
            TrySendError::Closed(_) => {
                tracing::debug!(name, "telemetry channel closed; dropping event");
            }
        }
    }
}

/// Effect side: detached, so no caller ever waits on an analytics round-trip.
pub fn send(client: &Arc<Client>, session_id: &str, event: TelemetryEvent) {
    // Tracked, so the replay ack waits until the frame is sent and answered.
    let client = client.clone();
    let session_id = session_id.to_owned();
    crate::work::spawn(async move { deliver(&client, &session_id, event).await });
}

/// Send what is still queued, concurrently, so the last actions (such as
/// `/exit`) are not lost with the event loop.
pub async fn flush(
    client: &Client,
    session_id: &str,
    events: &mut tokio::sync::mpsc::Receiver<TelemetryEvent>,
) {
    let pending: Vec<_> = std::iter::from_fn(|| events.try_recv().ok())
        .map(|event| deliver(client, session_id, event))
        .collect();
    futures::future::join_all(pending).await;
}

/// The only place that touches the wire: writes the frame, returns the wait for its answer.
fn deliver(
    client: &Client,
    session_id: &str,
    event: TelemetryEvent,
) -> impl std::future::Future<Output = ()> + Send + 'static {
    let name = event.name;
    let params = TelemetryRecordParams {
        session_id: session_id.to_owned(),
        name: name.to_owned(),
        properties: event.properties,
        correlate_last_request: false,
    };
    let sent = serde_json::to_value(params)
        .map_err(anyhow::Error::from)
        .and_then(|value| client.send_now(method::TELEMETRY_RECORD, value));
    async move {
        let error = match sent {
            Ok(answer) => match answer.await {
                Ok(Ok(_)) => return,
                Ok(Err(failure)) => failure.to_string(),
                Err(_) => "response channel dropped".to_owned(),
            },
            Err(error) => error.to_string(),
        };
        tracing::debug!(%error, name, "telemetry record failed");
    }
}

pub fn slash_command_used(app: &App, command: &str, command_type: &str) {
    record(
        app,
        event::SLASH_COMMAND_USED,
        bmap(json!({
            "command": command.trim_start_matches('/'),
            "command_type": command_type,
        })),
    );
}

/// A builtin command typed with arguments, such as `/loop 10m check the build`.
pub fn slash_command_with_args(app: &App, command: &str) {
    record(
        app,
        event::SLASH_COMMAND_USED,
        bmap(json!({
            "command": command.trim_start_matches('/'),
            "command_type": "builtin",
            "has_args": true,
        })),
    );
}

/// A builtin command opened by a click instead of typed; `entry_point` names the control.
pub fn slash_command_clicked(app: &App, command: &str, entry_point: &str) {
    record(
        app,
        event::SLASH_COMMAND_USED,
        bmap(json!({
            "command": command.trim_start_matches('/'),
            "command_type": "builtin",
            "entry_point": entry_point,
        })),
    );
}

/// Note a copy of the current selection on its surface and return its `source`: the code preview, a table cell rectangle, or none.
pub fn note_copy_source(app: &mut App) -> Option<&'static str> {
    let preview = crate::code_preview::telemetry::note_copy(app);
    let table_cell = app
        .selection
        .region
        .as_ref()
        .and_then(|region| region.table_cell.as_ref());
    preview.or_else(|| {
        table_cell
            .filter(|cell| cell.is_rectangle())
            .map(|_| crate::selection::TABLE_CELLS_COPY_SOURCE)
    })
}

/// A copy; `source` names the surface it came from where one is tagged, such as `code_preview`.
pub fn user_copied_text(app: &App, text: &str, source: Option<&str>) {
    let mut properties = bmap(json!({"text_length": text.chars().count()}));
    if let Some(source) = source {
        properties.insert("source".to_owned(), source.into());
    }
    record(app, event::USER_COPIED_TEXT, properties);
}

pub fn user_cancelled_action(app: &App, action: &str) {
    record(
        app,
        event::USER_CANCELLED_ACTION,
        bmap(json!({"action": action})),
    );
}

/// Recorded client-side for the legacy harness only; unified records it server-side.
pub fn session_branched(app: &App, source_session_id: &str, new_session_id: &str) {
    record(
        app,
        event::SESSION_BRANCHED,
        bmap(json!({
            "source_session_id": source_session_id,
            "new_session_id": new_session_id,
        })),
    );
}

/// A `/cd` ended. `status` is success, cancelled or error; `reason` says why it
/// did not move: refused_busy, trust_declined, not_a_directory or error. Never a path.
pub fn session_relocation_done(app: &App, status: &str, reason: Option<&str>) {
    record(
        app,
        event::SESSION_RELOCATION_DONE,
        bmap(json!({"status": status, "reason": reason})),
    );
}

/// The session list opened; `trigger` is left, footer, sessions_command, resume_command or startup.
pub fn session_search_opened(app: &App, trigger: &str) {
    record(
        app,
        event::SESSION_SEARCH_OPENED,
        bmap(json!({"trigger": trigger})),
    );
}

/// One action on a session of the list; never a path, title or search text.
pub fn session_search_selected(
    app: &App,
    action: &str,
    position: Option<usize>,
    search_active: bool,
    same_project: Option<bool>,
) {
    let properties = json!({
        "action": action,
        "position": position,
        "search_active": search_active,
        "same_project": same_project,
    });
    record(app, event::SESSION_SEARCH_SELECTED, bmap(properties));
}

/// A `/trusted-folders` change the server stored; the path never leaves the machine.
pub fn trusted_folder_updated(app: &App, action: &str) {
    record(
        app,
        event::TRUSTED_FOLDER_UPDATED,
        bmap(json!({"action": action})),
    );
}

/// A `/hooks` change the server stored (`status` success) or refused (failed); names, commands and paths never leave the machine.
pub fn hook_updated(app: &App, action: &str, scope: &str, hook_type: &str, stored: bool) {
    let status = if stored { "success" } else { "failed" };
    record(
        app,
        event::HOOK_UPDATED,
        bmap(json!({"action": action, "scope": scope, "hook_type": hook_type, "status": status})),
    );
}

/// Ctrl+X entered navigation mode, `landed_on` the conversation, the rail's chips or the input box.
pub fn navigation_mode_started(app: &App, landed_on: &str) {
    let mouse = crate::terminal::captures_mouse(app.session.startup_config.enable_mouse_capture);
    record(
        app,
        event::NAVIGATION_MODE_STARTED,
        bmap(json!({"landed_on": landed_on, "has_mouse_capture": mouse})),
    );
}

/// The first Normal-mode entry since `vim_keybindings` turned on.
pub fn vim_normal_mode_entered(app: &App) {
    record(app, event::VIM_NORMAL_MODE_ENTERED, BTreeMap::new());
}

/// The tmux `mouse off` warning was filed in the startup box.
pub fn tmux_mouse_hint_rendered(app: &App) {
    record(app, event::TMUX_MOUSE_HINT_RENDERED, BTreeMap::new());
}

/// The user hid the tmux `mouse off` warning for good.
pub fn tmux_mouse_hint_disabled(app: &App, entry_point: &str) {
    record(
        app,
        event::TMUX_MOUSE_HINT_DISABLED,
        bmap(json!({"entry_point": entry_point})),
    );
}

/// `/raw` switched agent messages between raw Markdown and formatted rendering.
pub fn raw_mode_toggled(app: &App, enabled: bool) {
    record(
        app,
        event::RAW_MODE_TOGGLED,
        bmap(json!({"enabled": enabled})),
    );
}

/// Ctrl+F grew a status rail window to the terminal's height, or shrank it back.
pub fn rail_window_toggled(app: &App, expanded: bool, window: crate::rail::Item) {
    let window = format!("{window:?}").to_lowercase();
    record(
        app,
        event::RAIL_WINDOW_TOGGLED,
        bmap(json!({"expanded": expanded, "window": window})),
    );
}

pub fn voice_mode_toggled(app: &App, enabled: bool) {
    record(
        app,
        event::VOICE_MODE_TOGGLED,
        bmap(json!({"enabled": enabled})),
    );
}

/// A `json!` object as the `properties` map of a `telemetry/record` request.
pub fn bmap(value: Value) -> BTreeMap<String, Value> {
    serde_json::from_value(value).unwrap_or_default()
}
