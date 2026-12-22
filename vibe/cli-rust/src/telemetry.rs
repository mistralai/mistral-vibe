//! Client-side event recording.

use std::collections::BTreeMap;
use std::sync::Arc;

use serde_json::{json, Value};
use tokio::sync::mpsc::error::TrySendError;

use crate::app::App;
use crate::server::{method, Client, TelemetryRecordParams};

pub mod environment;
pub mod install;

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

/// The `@` mention event, queued once the prompt runs.
pub fn at_mention_inserted(app: &App, mentions: Option<&Value>, message_id: &str) {
    if let Some(properties) = mention_properties(mentions, message_id) {
        record(app, event::AT_MENTION_INSERTED, properties);
    }
}

/// `mentions` (the prompt's `MentionStats`) counting `plugins` plugin chips as
/// `plugin` mentions too; counts only, never names.
pub fn with_plugin_mentions(mentions: Option<&Value>, plugins: usize) -> Option<Value> {
    if plugins == 0 {
        return mentions.cloned();
    }
    let mut stats = mentions
        .filter(|stats| stats.is_object())
        .cloned()
        .unwrap_or_else(|| json!({}));
    let count = stats.get("count").and_then(Value::as_u64).unwrap_or(0);
    stats["count"] = json!(count + plugins as u64);
    if !stats.get("contextTypes").is_some_and(Value::is_object) {
        stats["contextTypes"] = json!({});
    }
    let types = &mut stats["contextTypes"];
    let before = types.get("plugin").and_then(Value::as_u64).unwrap_or(0);
    types["plugin"] = json!(before + plugins as u64);
    Some(stats)
}

/// `at_mention_inserted` for async effects that start the turn themselves.
pub fn record_mentions(tx: Option<&TelemetrySender>, mentions: Option<&Value>, message_id: &str) {
    if let Some(properties) = mention_properties(mentions, message_id) {
        enqueue(tx, event::AT_MENTION_INSERTED, properties);
    }
}

/// `vibe.at_mention_inserted` properties; `None` at zero mentions.
pub fn mention_properties(
    mentions: Option<&Value>,
    message_id: &str,
) -> Option<BTreeMap<String, Value>> {
    let mentions = mentions?;
    let count = mentions.get("count").and_then(Value::as_u64).unwrap_or(0);
    if count == 0 {
        return None;
    }
    let extensions = mentions.get("fileExtensions").filter(|value| {
        value
            .as_object()
            .is_some_and(|extensions| !extensions.is_empty())
    });
    Some(bmap(json!({
        "nb_mentions": count,
        "context_types": mentions.get("contextTypes"),
        "file_extensions": extensions,
        "message_id": message_id,
    })))
}

/// A `json!` object as the `properties` map of a `telemetry/record` request.
pub fn bmap(value: Value) -> BTreeMap<String, Value> {
    serde_json::from_value(value).unwrap_or_default()
}

/// Event names, identical across every Vibe emitter so the datalake sees one
/// stream per event regardless of which client produced it.
pub mod event {
    pub const STARTUP: &str = "vibe.startup";
    pub const VERSION_UPDATED: &str = "vibe.version.updated";
    pub const SLASH_COMMAND_USED: &str = "vibe.slash_command_used";
    pub const MODEL_SELECTION_OPENED: &str = "vibe.model_selection.opened";
    pub const MODEL_SELECTION_SELECTED: &str = "vibe.model_selection.selected";
    /// `/model` listed plan-locked models with the upgrade link; Desktop sends the same names.
    pub const UPSELL_RENDERED: &str = "vibe.upsell.rendered";
    /// Enter opened, or `c` copied, the upgrade link of a locked model.
    pub const UPSELL_CTA_CLICKED: &str = "vibe.upsell.cta_clicked";
    pub const API_KEY_OPENED: &str = "vibe.api_key.opened";
    pub const API_KEY_DONE: &str = "vibe.api_key.done";
    pub const AT_MENTION_INSERTED: &str = "vibe.at_mention_inserted";
    pub const USER_COPIED_TEXT: &str = "vibe.user_copied_text";
    pub const USER_CANCELLED_ACTION: &str = "vibe.user_cancelled_action";
    pub const SESSION_BRANCHED: &str = "vibe.session_branched";
    pub const VOICE_MODE_TOGGLED: &str = "vibe.voice_mode_toggled";
    pub const RAW_MODE_TOGGLED: &str = "vibe.raw_mode_toggled";
    pub const RAIL_WINDOW_TOGGLED: &str = "vibe.rail_window.toggled";
    pub const VIM_NORMAL_MODE_ENTERED: &str = "vibe.vim_normal_mode_entered";
    /// Ctrl+X entered keyboard navigation mode.
    pub const NAVIGATION_MODE_STARTED: &str = "vibe.navigation_mode.started";
    pub const TMUX_MOUSE_HINT_RENDERED: &str = "vibe.tmux_mouse_hint.rendered";
    pub const TMUX_MOUSE_HINT_DISABLED: &str = "vibe.tmux_mouse_hint.disabled";
    /// The code preview popup was first painted, so the user saw it.
    pub const CODE_PREVIEW_OPENED: &str = "vibe.code_preview.opened";
    /// A code preview attempt ended: `success` once seen, `error` on a failed read, else `cancelled`.
    pub const CODE_PREVIEW_DONE: &str = "vibe.code_preview.done";
    pub const TRUSTED_FOLDER_UPDATED: &str = "vibe.trusted_folder.updated";
    /// A `loops/*` change from the `/loop` manager settled; Desktop sends the same name and schema.
    pub const SCHEDULE_DONE: &str = "vibe.schedule.done";
    pub const HOOK_UPDATED: &str = "vibe.hook.updated";
    pub const TRANSCRIPTION_START: &str = "vibe.audio.transcription.start";
    pub const TRANSCRIPTION_CANCEL: &str = "vibe.audio.transcription.cancel_recording";
    pub const TRANSCRIPTION_DONE: &str = "vibe.audio.transcription.done";
    pub const TRANSCRIPTION_ERROR: &str = "vibe.audio.transcription.error";
    pub const READ_ALOUD_REQUESTED: &str = "vibe.read_aloud.requested";
    pub const READ_ALOUD_PLAY_STARTED: &str = "vibe.read_aloud.play_started";
    pub const READ_ALOUD_ENDED: &str = "vibe.read_aloud.ended";
    /// A `/cd` ended: `status` success, cancelled or error, with a `reason` when it did not move.
    pub const SESSION_RELOCATION_DONE: &str = "vibe.session_relocation.done";
    /// The Sessions page, the list of every session, opened.
    pub const SESSION_SEARCH_OPENED: &str = "vibe.session_search.opened";
    /// An action on a session row of that list (open, new, archive, rename, filters).
    pub const SESSION_SEARCH_SELECTED: &str = "vibe.session_search.selected";
    /// Phase 1 OIDC soft-migration prompt was shown to an eligible CLI API-key user.
    pub const OIDC_MIGRATION_PROMPT_SHOWN: &str = "vibe.oidc_migration.prompt_shown";
    /// User chose an action (`accept`, `later`) on the OIDC soft-migration prompt.
    pub const OIDC_MIGRATION_PROMPT_ACTION: &str = "vibe.oidc_migration.prompt_action";
    /// End-to-end outcome of an accepted OIDC soft-migration attempt and local API key removal state.
    pub const OIDC_MIGRATION_OUTCOME: &str = "vibe.oidc_migration.outcome";
    /// Interactive 401 -> OIDC sign-in recovery prompt was shown.
    pub const OIDC_RECOVERY_PROMPT_SHOWN: &str = "vibe.oidc_recovery.prompt_shown";
    /// End-to-end outcome of a 401 -> OIDC sign-in recovery prompt.
    pub const OIDC_RECOVERY_OUTCOME: &str = "vibe.oidc_recovery.outcome";
    /// A `/skills` change answered, success or error, as are the four after it.
    pub const SKILL_IMPORTED: &str = "vibe.skill.imported";
    pub const SKILL_UPDATED: &str = "vibe.skill.updated";
    pub const SKILL_REMOVED: &str = "vibe.skill.removed";
    pub const SKILL_TOGGLED: &str = "vibe.skill.toggled";
    pub const SKILL_DELETED: &str = "vibe.skill.deleted";
    /// A skill's page in `/skills` shown.
    pub const SKILL_VIEWED: &str = "vibe.skill.viewed";
    /// A local skill's `SKILL.md` opened in the editor from `/skills`.
    pub const SKILL_OPENED: &str = "vibe.skill.opened";
    /// `/skills` left the skill creator in the composer for a new skill.
    pub const SKILL_CREATION_STARTED: &str = "vibe.skill.creation.started";
    /// The Shared tab of `/skills` shown with its catalog answered, once per opening.
    pub const SKILL_CATALOG_VIEWED: &str = "vibe.skill_catalog.viewed";
    /// A session start announced newer versions of pinned shared skills.
    pub const SKILL_UPDATE_NOTICE_RENDERED: &str = "vibe.skill_update_notice.rendered";
}
