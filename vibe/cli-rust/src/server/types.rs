//! Wire types for the Vibe app-server JSON-RPC subset used by the TUI.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::effect::EffectEntry;
use super::images::ImageAttachment;

/// History entries any session read asks for, everywhere.
pub const HISTORY_LIMIT: u32 = 200;

/// Methods this client issues. Everything else on the server is intentionally unused.
pub mod method {
    pub const INITIALIZE: &str = "initialize";
    pub const INITIALIZED: &str = "initialized";
    pub const SESSION_START: &str = "session/start";
    pub const SESSION_LIST: &str = "session/list";
    pub const SESSION_READ: &str = "session/read";
    pub const SESSION_HISTORY_LIST: &str = "session/history/list";
    pub const SESSION_STOP: &str = "session/stop";
    pub const SESSION_RESUME: &str = "session/resume";
    pub const SESSION_CONTINUE: &str = "session/continue";
    /// Archive or unarchive a saved session (app-server `SessionArchiveParams`).
    pub const SESSION_ARCHIVE: &str = "session/archive";
    pub const SESSION_LEASE_SUBSCRIBE: &str = "session/lease/subscribe";
    pub const SESSION_READY_WAIT: &str = "session/ready/wait";
    /// Experimental: wait until no subagent of the session has a turn running.
    pub const SESSION_SUBAGENTS_WAIT: &str = "session/subagents/wait";
    /// Experimental: interrupt every running subagent of the session.
    pub const SESSION_SUBAGENTS_INTERRUPT: &str = "session/subagents/interrupt";
    /// Experimental: what each subagent of the session did.
    pub const SESSION_SUBAGENTS_READ: &str = "session/subagents/read";
    pub const RUNTIME_READ: &str = "runtime/read";
    pub const CONFIG_READ: &str = "config/read";
    /// The JSON schema of the user config, each builtin tool's settings included.
    pub const CONFIG_SCHEMA: &str = "config/schema";
    pub const WORKSPACE_PROMPT_PREPARE: &str = "workspace/prompt/prepare";
    /// Whether the cwd is trusted, plus what the gate must show when it is not.
    pub const WORKSPACE_TRUST_STATUS: &str = "workspace/trust/status";
    /// The answer the user gave the gate.
    pub const WORKSPACE_TRUST_DECISION: &str = "workspace/trust/decision";
    /// Untrusted local config folders the client warns about once per folder.
    pub const WORKSPACE_TRUST_UNTRUSTED_CONFIG: &str = "workspace/trust/untrustedConfig";
    /// Every persisted trust decision, browsed by `/trusted-folders`.
    pub const WORKSPACE_TRUST_FOLDERS_LIST: &str = "workspace/trust/folders/list";
    /// Move one persisted decision to the other list, or drop it.
    pub const WORKSPACE_TRUST_FOLDERS_UPDATE: &str = "workspace/trust/folders/update";
    /// Check a typed path and list the directories completing it.
    pub const WORKSPACE_TRUST_FOLDERS_INSPECT: &str = "workspace/trust/folders/inspect";
    /// Trust a new folder and everything under it.
    pub const WORKSPACE_TRUST_FOLDERS_ADD: &str = "workspace/trust/folders/add";
    /// The hooks files a session in a folder reads, browsed by `/hooks`.
    pub const HOOKS_LIST: &str = "hooks/list";
    /// Add a hook to an editable hooks file, or replace one.
    pub const HOOKS_SAVE: &str = "hooks/save";
    /// Remove a hook from an editable hooks file.
    pub const HOOKS_DELETE: &str = "hooks/delete";
    /// Queue a user turn.
    pub const TURN_ENQUEUE: &str = "session/turn/enqueue";
    /// Start a turn immediately, bypassing the queue.
    pub const TURN_START: &str = "turn/start";
    /// Drop a queued prompt that has not been promoted yet.
    pub const TURN_QUEUE_REMOVE: &str = "session/turn/queue/remove";
    /// Rewrite a queued prompt in place, keeping its id and FIFO position.
    pub const TURN_QUEUE_REPLACE: &str = "session/turn/queue/replace";
    /// Hold a queued prompt on the server while the user edits it.
    pub const TURN_QUEUE_EDIT_START: &str = "session/turn/queue/edit/start";
    /// Save an edited queued prompt and release its edit hold.
    pub const TURN_QUEUE_EDIT_SAVE: &str = "session/turn/queue/edit/save";
    /// Release an edit hold unchanged.
    pub const TURN_QUEUE_EDIT_CANCEL: &str = "session/turn/queue/edit/cancel";
    /// Drop an abandoned edit hold and pause the queue.
    pub const TURN_QUEUE_EDIT_ABANDON: &str = "session/turn/queue/edit/abandon";
    /// Atomically transfer an accepted queue item into the active turn.
    pub const TURN_QUEUE_STEER: &str = "session/turn/queue/steer";
    /// Release a queue the server paused, e.g. after an interrupt.
    pub const TURN_QUEUE_RESUME: &str = "session/turn/queue/resume";
    /// Start a fresh conversation while retaining the current session attachment.
    pub const SESSION_HISTORY_CLEAR: &str = "session/history/clear";
    /// Switch the session's agent.
    pub const SESSION_AGENT_UPDATE: &str = "session/agent/update";
    /// Switch the session's approval policy.
    pub const SESSION_APPROVAL_POLICY_UPDATE: &str = "session/approvalPolicy/update";
    /// Whether rewinding to a history entry would restore files on disk.
    pub const SESSION_REWIND_READ: &str = "session/rewind/read";
    /// Truncate the conversation at a user entry, optionally restoring files.
    pub const SESSION_REWIND: &str = "session/rewind";
    /// Replace, in place, either the user entry and what follows it, or what precedes it, with a summary.
    pub const SESSION_REWIND_SUMMARIZE: &str = "session/rewind/summarize";
    /// Copy the session into a new one, attached or left on disk (`/branch`).
    pub const SESSION_FORK: &str = "session/fork";
    /// Cancel the in-progress turn.
    pub const TURN_INTERRUPT: &str = "turn/interrupt";
    /// Compact conversation history by summarizing.
    pub const SESSION_COMPACT: &str = "session/compact";
    /// Run or interrupt a user-entered `!` command.
    pub const SESSION_SHELL_COMMAND: &str = "session/shellCommand";
    /// Read the config field views the `/config` settings screen renders.
    pub const CONFIG_FIELDS_READ: &str = "config/fields/read";
    /// Read the whole effective config the session runs with, credentials redacted.
    pub const CONFIG_EFFECTIVE_READ: &str = "config/effective/read";
    /// Persist a config change (e.g. the theme picker sets `/theme`).
    pub const CONFIG_WRITE: &str = "config/write";
    /// Persist a saved model/thinking pick; a running turn parks it instead of refusing it.
    pub const CONFIG_MODEL_WRITE: &str = "config/model/write";
    /// Re-read config and runtime after a change.
    pub const CONFIG_RELOAD: &str = "config/reload";
    /// Read the proxy variables `/proxy-setup` edits.
    pub const CONFIG_PROXY_READ: &str = "config/proxy/read";
    /// Persist the changed proxy variables.
    pub const CONFIG_PROXY_WRITE: &str = "config/proxy/write";
    /// The pre-session setup surface (app-server `_setup.py`).
    pub const SETUP_LOGOUT: &str = "setup/logout";
    pub const SETUP_STATUS: &str = "setup/status";
    pub const SETUP_STORE_CREDENTIAL: &str = "setup/store-credential";
    pub const SETUP_SUBMIT_CHOICES: &str = "setup/submit-choices";
    pub const SESSION_LOG_READ: &str = "session/log/read";
    /// The `/context` breakdown of what fills the context window.
    pub const SESSION_CONTEXT_READ: &str = "session/context/read";
    /// The notes `/scratchpad` shows, read without a model call.
    pub const SESSION_SCRATCHPAD_READ: &str = "session/scratchpad/read";
    /// A `/btw` side question answered from the conversation.
    pub const SESSION_SIDE_QUESTION: &str = "session/sideQuestion";
    /// Live session logs paged into the `/debug` console.
    pub const DIAGNOSTICS_LOGS_READ: &str = "diagnostics/logs/read";
    pub const SESSION_RENAME: &str = "session/rename";
    /// Move a session to another folder in place.
    pub const SESSION_RELOCATE: &str = "session/relocate";
    pub const SESSION_MARK_AS_SEEN: &str = "session/markAsSeen";
    pub const SESSION_MARK_AS_UNSEEN: &str = "session/markAsUnseen";
    pub const PROJECTS_LIST: &str = "projects/list";
    /// Create, replace, edit, pause or resume the session's goal.
    pub const GOAL_SET: &str = "goal/set";
    pub const GOAL_CLEAR: &str = "goal/clear";
    pub const BACKGROUND_PROCESS_STOP: &str = "session/backgroundProcess/stop";
    pub const BACKGROUND_PROCESS_OUTPUT: &str = "session/backgroundProcess/output";
    pub const IDENTITY_READ: &str = "identity/read";
    pub const ACCOUNT_READ: &str = "account/read";
    /// Redacted active-provider snapshot behind the `/status` section.
    pub const PROVIDER_AUTH_READ: &str = "providerAuth/read";
    /// MCP servers and workspace connectors browsed by `/mcp`.
    pub const MCP_READ: &str = "mcp_catalog/read";
    pub const MCP_REFRESH: &str = "mcp_catalog/refresh";
    pub const MCP_TOGGLE: &str = "mcp_catalog/toggle";
    /// Connectors are toggled on their own catalog, keyed by alias.
    pub const CONNECTOR_TOGGLE: &str = "connector_catalog/toggle";
    /// The connector catalog; the only answer carrying the Studio `manageUrl`.
    pub const CONNECTOR_CATALOG_READ: &str = "connector_catalog/read";
    /// Re-fetch the workspace connector catalog.
    pub const CONNECTOR_CATALOG_REFRESH: &str = "connector_catalog/refresh";
    /// Create the connection a no-auth connector needs, then re-fetch the catalog.
    pub const CONNECTOR_CONNECT: &str = "connector_catalog/connect";
    /// Schedule a loop from an `interval` or a `cron`.
    pub const LOOPS_CREATE: &str = "loops/create";
    /// Replace a loop's prompt and schedule, keeping its id.
    pub const LOOPS_UPDATE: &str = "loops/update";
    /// Make a loop due now, keeping its schedule.
    pub const LOOPS_RUN: &str = "loops/run";
    /// Stop a loop from running until resumed.
    pub const LOOPS_PAUSE: &str = "loops/pause";
    /// Schedule a paused loop's next run from now.
    pub const LOOPS_RESUME: &str = "loops/resume";
    /// Delete one scheduled loop.
    pub const LOOPS_DELETE: &str = "loops/delete";
    pub const MCP_ADD: &str = "mcp_catalog/add";
    pub const MCP_REMOVE: &str = "mcp_catalog/remove";
    pub const MCP_LOGIN: &str = "mcp_catalog/login";
    pub const MCP_LOGOUT: &str = "mcp_catalog/logout";
    /// The OAuth URL of a workspace connector, or none when it needs no auth.
    pub const CONNECTOR_AUTH_READ: &str = "connectors/auth/read";
    /// Re-discover the tools of one connector after its browser sign-in.
    pub const CONNECTOR_REFRESH: &str = "connectors/refresh";
    /// The session's plugin catalogue browsed by `/plugins`.
    pub const PLUGIN_CATALOG_READ: &str = "plugin_catalog/read";
    /// Re-pin the session's plugins (`/reload-plugins`).
    pub const PLUGIN_RELOAD: &str = "plugin/reload";
    /// Every installed plugin, on or off, as a session in a folder resolves them.
    pub const PLUGINS_LOCAL_LIST: &str = "plugins/local/list";
    /// Turn an installed plugin on or off in the user's config.
    pub const PLUGINS_LOCAL_SET_ENABLED: &str = "plugins/local/setEnabled";
    /// The session's installed skills browsed by `/skills`, one per pin.
    pub const SKILLS_INSTALLED: &str = "skills/installed";
    /// The shared skills `/skills` can import, and newer versions of frozen pins.
    pub const SKILLS_CATALOG: &str = "skills/catalog";
    /// The published versions of one registry skill and their aliases.
    pub const SKILLS_VERSIONS: &str = "skills/versions";
    /// One registry skill's body at a version.
    pub const SKILLS_DETAIL: &str = "skills/detail";
    /// Pinned skills with a newer version not announced yet.
    pub const SKILLS_UPDATES: &str = "skills/updates";
    /// Pin a registry skill into a scope at a version or alias, or re-pin it there.
    pub const SKILLS_IMPORT: &str = "skills/import";
    /// Unpin a registry skill from one scope.
    pub const SKILLS_REMOVE: &str = "skills/remove";
    /// Turn a skill on or off for every scope it is installed in.
    pub const SKILLS_SET_ENABLED: &str = "skills/setEnabled";
    /// Delete the folder of a local skill `skills/installed` lists.
    pub const SKILLS_DELETE_LOCAL: &str = "skills/deleteLocal";
    /// Client -> server: the semantic answer to a `callback/call` request.
    pub const CALLBACK_RESULT: &str = "callback/result";
    /// Ask the server-owned feedback resource whether the prompt is eligible.
    pub const FEEDBACK_SHOULD_SHOW: &str = "feedback/shouldShow";
    /// Persist that feedback was asked for, given, or snoozed.
    pub const FEEDBACK_RECORD: &str = "feedback/record";
    /// Record client-side feature telemetry through the server-owned resource.
    pub const TELEMETRY_RECORD: &str = "telemetry/record";
    /// Ask the narration resource for the spoken summary of a finished turn.
    pub const NARRATION_SUMMARIZE: &str = "narration/summarize";
    /// Remove a managed worktree (app-server `WorkspaceWorktreeRemoveParams`).
    pub const WORKSPACE_WORKTREE_REMOVE: &str = "workspace/git/worktrees/remove";
    /// The session's PR/MR artifacts (app-server `artifacts/list`).
    pub const ARTIFACTS_LIST: &str = "artifacts/list";
    /// Refresh the session's PR/MR statuses from their provider (app-server `artifacts/sync`).
    pub const ARTIFACTS_SYNC: &str = "artifacts/sync";
    /// Mark PR/MR artifacts as seen (app-server `artifacts/markViewed`).
    pub const ARTIFACTS_MARK_VIEWED: &str = "artifacts/markViewed";
    /// Vibe's disk usage from the shared cache, answered at once.
    pub const STORAGE_USAGE_READ: &str = "storage/usage/read";
    /// Start a storage scan; the result comes as `storage/usage/updated`.
    pub const STORAGE_USAGE_REFRESH: &str = "storage/usage/refresh";
    /// Remove leftover worktrees and unknown folders; a removal starts a refresh.
    pub const STORAGE_LEFTOVERS_CLEAN: &str = "storage/leftovers/clean";
    /// Cancel an in-flight leftover cleanup.
    pub const STORAGE_LEFTOVERS_CLEAN_CANCEL: &str = "storage/leftovers/clean/cancel";
    /// Delete sessions, then the worktrees no session still claims; then a refresh.
    pub const STORAGE_SESSIONS_DELETE: &str = "storage/sessions/delete";
}

/// Callback kinds the client advertises at `initialize` and knows how to answer.
pub const CALLBACK_KINDS: [&str; 2] = ["approval", "user_input"];

/// Server -> client request methods this client answers.
pub mod server_method {
    /// The server asks the client to resolve an open callback (e.g. approval).
    pub const CALLBACK_CALL: &str = "callback/call";
}

/// Server -> client notification methods this client reduces.
pub mod notification {
    pub const SERVER_DISCONNECTED: &str = "__server_disconnected";
    /// The shared server stops: the end of stream that follows is its stop, not a crash.
    pub const SERVER_CLOSING: &str = "server/closing";
    /// The shared server dropped notifications to this connection and caught up: read again.
    pub const CONNECTION_RESYNC: &str = "connection/resync";
    /// Client-synthesized: a `callback/result` denial was rejected by the server
    /// (sent by the deny watcher, reduced by the headless consumer).
    pub const CALLBACK_RESULT_FAILED: &str = "__callback_result_failed";
    /// Replay-server only: every frame a request released has been written.
    pub const REPLAY_DRAINED: &str = "replay/drained";
    /// Replay-server only: a harness fence, written after the gated event it follows.
    pub const REPLAY_FENCE: &str = "replay/fence";
    pub const RUNTIME_UPDATED: &str = "runtime/updated";
    /// A `/btw` answer as written so far, for the request naming it.
    pub const SESSION_SIDE_QUESTION_DELTA: &str = "session/sideQuestion/delta";
    pub const SESSION_SNAPSHOT: &str = "session/snapshot";
    pub const SESSION_UPDATED: &str = "session/updated";
    pub const HISTORY_ENTRY_ADDED: &str = "history/entryAdded";
    pub const HISTORY_ENTRY_UPDATED: &str = "history/entryUpdated";
    pub const TURN_STARTED: &str = "turn/started";
    pub const TURN_COMPLETED: &str = "turn/completed";
    /// The authoritative prompt queue after every accept, promotion or removal.
    pub const TURN_QUEUE_UPDATED: &str = "turn/queueUpdated";
    pub const SESSION_STATS_UPDATED: &str = "session/statsUpdated";
    /// The server finished compacting the conversation history.
    pub const SESSION_COMPACTED: &str = "session/compacted";
    /// A child (subagent) session was added or changed.
    pub const CHILD_SESSION_UPDATED: &str = "session/childSessionUpdated";
    /// The session's context was cleared and replaced.
    pub const SESSION_CONTEXT_CLEARED: &str = "session/contextCleared";
    /// Operational warning pushed by the server.
    pub const WARNING: &str = "warning";
    /// Operational error pushed by the server.
    pub const ERROR: &str = "error";
    /// A turn is retrying after a transient failure.
    pub const TURN_RETRYING: &str = "turn/retrying";
    /// URL to open while an `mcp_catalog/login` request is in flight.
    pub const MCP_AUTH_URL: &str = "mcp_catalog/authUrl";
    /// The `--agent-socket` server aborted the run, with its message.
    pub const AGENT_SOCKET_ABORTED: &str = "agentSocket/aborted";
    /// Compatibility duplicate the catalog publishes alongside the canonical
    /// notification; consumed without acting on it.
    pub const MCP_AUTH_URL_LEGACY: &str = "mcp/authUrl";
    /// A session lease was acquired or released; `leaseHolder` is null on release.
    pub const SESSION_LEASE_UPDATED: &str = "session/lease/updated";
    /// The server's lease watch died; held locks can no longer be trusted.
    pub const SESSION_LEASE_ENDED: &str = "session/lease/ended";
    /// Sessionless: a storage scan started (`refreshing`) or ended with its result.
    pub const STORAGE_USAGE_UPDATED: &str = "storage/usage/updated";
    /// Sessionless: progress update of an in-flight leftover cleanup.
    pub const STORAGE_LEFTOVERS_CLEAN_PROGRESS: &str = "storage/leftovers/clean/progress";
    /// A session artifact (PR/MR) was detected or discovered.
    pub const ARTIFACTS_CREATED: &str = "artifacts/created";
    /// A session artifact changed (markViewed, provider sync).
    pub const ARTIFACTS_UPDATED: &str = "artifacts/updated";
    pub const ARTIFACTS_DISMISSED: &str = "artifacts/dismissed";
}

// JSON-RPC envelopes.

/// Outgoing request. `id` absent => notification (no response expected).
#[derive(Debug, Serialize)]
pub struct Request<'a> {
    pub jsonrpc: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub id: Option<u64>,
    pub method: &'a str,
    pub params: Value,
}

impl<'a> Request<'a> {
    pub fn call(id: u64, method: &'a str, params: Value) -> Self {
        Self {
            jsonrpc: "2.0",
            id: Some(id),
            method,
            params,
        }
    }

    pub fn notify(method: &'a str, params: Value) -> Self {
        Self {
            jsonrpc: "2.0",
            id: None,
            method,
            params,
        }
    }
}

/// Any inbound line from the server, discriminated after parse by id/method.
#[derive(Debug, Deserialize)]
pub struct Incoming {
    #[serde(default)]
    pub id: Option<u64>,
    #[serde(default)]
    pub method: Option<String>,
    #[serde(default)]
    pub params: Option<Value>,
    #[serde(default)]
    pub result: Option<Value>,
    #[serde(default)]
    pub error: Option<RpcError>,
}

#[derive(Debug, Deserialize)]
pub struct RpcError {
    /// The app-server sends `ProtocolErrorCode` strings (`"conflict"`), plain
    /// JSON-RPC peers send integers; a rejected code would drop the whole frame
    /// and hang the caller, so it stays untyped.
    #[serde(default)]
    pub code: Value,
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub data: Option<Value>,
}

impl RpcError {
    /// The code as written, without JSON quoting.
    pub fn code(&self) -> String {
        match self.code.as_str() {
            Some(text) => text.to_owned(),
            None => self.code.to_string(),
        }
    }

    /// Whether this is an authentication error (`unauthorized` code).
    pub fn is_unauthorized(&self) -> bool {
        self.code() == "unauthorized"
    }

    /// Whether this is a config validation error (`data.kind == "configuration"`).
    pub fn is_config_error(&self) -> bool {
        self.code() == "invalid_params"
            && self
                .data
                .as_ref()
                .and_then(|d| d.get("kind"))
                .and_then(Value::as_str)
                == Some("configuration")
    }

    /// The `data.harnessCode` the app-server attaches to a mapped harness error.
    pub fn harness_code(&self) -> Option<&str> {
        self.data
            .as_ref()
            .and_then(|d| d.get("harnessCode"))
            .and_then(Value::as_str)
    }

    /// Whether this is a session-busy conflict (`conflict` + `harnessCode == "session_busy"`).
    pub fn is_session_busy(&self) -> bool {
        self.code() == "conflict" && self.harness_code() == Some("session_busy")
    }

    /// Whether a new session's ID is a saved session's (`conflict` + `harnessCode == "session_exists"`).
    pub fn is_session_exists(&self) -> bool {
        self.code() == "conflict" && self.harness_code() == Some("session_exists")
    }

    /// Whether the peer does not know the method (an older app-server).
    pub fn is_method_not_found(&self) -> bool {
        matches!(self.code().as_str(), "method_not_found" | "-32601")
    }

    /// Construct a synthetic error for transport/serialization failures.
    pub fn synthetic(code: &str, message: &str) -> Self {
        Self {
            code: Value::String(code.to_owned()),
            message: message.to_owned(),
            data: None,
        }
    }
}

// Request params (client -> server). camelCase, no extra fields.

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct InitializeParams {
    pub client_info: ClientInfo,
    pub capabilities: ClientCapabilities,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ClientInfo {
    pub name: String,
    /// App-server `ClientInfo.entrypoint`: `programmatic` in headless mode, `cli`
    /// for the TUI, `acp` for `vibe-acp --setup`. Drives analytics launch-context
    /// (ADR 0008).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub entrypoint: Option<String>,
    pub version: String,
    /// App-server `ClientInfo.title`: the human-facing client name, `None` when the
    /// surface has none.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    /// App-server `ClientInfo.terminal_emulator`: the detected host terminal, one
    /// of `terminal_detect`'s `TerminalEmulator` values.
    pub terminal_emulator: String,
}

/// Advertises the callback kinds the client answers (`approval`, `user_input`).
#[derive(Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ClientCapabilities {
    pub callback_kinds: Vec<String>,
    pub client_tools: Vec<String>,
    pub disabled_notifications: Vec<String>,
    #[serde(skip_serializing_if = "skip_default_bool")]
    pub child_session_events: bool,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionStartParams {
    pub agent_config: AgentConfig,
    pub history_limit: u32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<String>,
    #[serde(skip_serializing_if = "skip_default_bool")]
    pub session_only: bool,
    /// `"ephemeral"` for a session started only to warm the engine up before a
    /// resume: the server counts it as opened only once it gets a message.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub kind: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
}

/// `WorktreeInput` (app-server `protocol.py`): create-or-reuse a named worktree,
/// or let the server name one from the prompt. Field order matches the server
/// models so the wire shape is identical.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "kind", rename_all = "lowercase")]
pub enum WorktreeInput {
    Create {
        branch: String,
        name: String,
    },
    Auto {
        #[serde(skip_serializing_if = "Option::is_none")]
        prompt: Option<String>,
    },
}

/// Fields of the app-server `AgentConfig` the client sends at
/// `session/start`. Only `cwd` is set in interactive mode; headless mode sets
/// the budget and tool-filter fields.
#[derive(Debug, Clone, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AgentConfig {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cwd: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub agent: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub approval_policy: Option<String>,
    #[serde(skip_serializing_if = "skip_default_bool")]
    pub auto_approve: bool,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub enabled_tools: Vec<String>,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub disabled_tools: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_turns: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_price: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_session_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub system_prompt: Option<String>,
    #[serde(skip_serializing_if = "skip_default_bool", default)]
    pub headless: bool,
    #[serde(skip_serializing_if = "skip_default_bool", default)]
    pub trust_workspace: bool,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub workspace_roots: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub worktree: Option<WorktreeInput>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub terminal_key: Option<String>,
}

fn skip_default_bool(b: &bool) -> bool {
    !*b
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeReadParams {
    pub session_id: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnEnqueueParams {
    pub idempotency_key: String,
    pub session_id: String,
    pub entries: Vec<TurnInputEntry>,
}

/// `turn/start` params (app-server `TurnStartParams`): start a turn immediately,
/// bypassing the queue. `injected` suppresses the user-message projection.
/// Null fields match the server's wire format.
#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnStartParams {
    pub idempotency_key: Option<String>,
    pub session_id: String,
    pub message: Vec<ContentBlock>,
    pub injected: bool,
    pub client_user_message_id: Option<String>,
    pub auto_title: Option<String>,
    pub user_display_content: Option<serde_json::Value>,
    pub mention_stats: Option<serde_json::Value>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnQueueReplaceParams {
    pub idempotency_key: String,
    pub session_id: String,
    pub queue_item_id: String,
    pub entries: Vec<TurnInputEntry>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnQueueEditParams {
    pub session_id: String,
    pub queue_item_id: String,
    pub edit_id: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnQueueEditSaveParams {
    pub session_id: String,
    pub queue_item_id: String,
    pub edit_id: String,
    pub idempotency_key: String,
    pub entries: Vec<TurnInputEntry>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnQueueRemoveParams {
    pub session_id: String,
    pub queue_item_id: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnQueueSteerParams {
    pub session_id: String,
    pub queue_item_id: String,
    pub expected_turn_id: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnInputEntry {
    pub annotations: BTreeMap<String, serde_json::Value>,
    pub content: Vec<ContentBlock>,
    /// Client-assigned id echoed back as the user entry's `id` for dedupe.
    pub entry_id: String,
    pub role: &'static str,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "lowercase")]
pub enum ContentBlock {
    Text {
        text: String,
    },
    Image {
        uri: String,
        #[serde(rename = "mediaType", default)]
        media_type: Option<String>,
        #[serde(rename = "altText", default)]
        alt_text: Option<String>,
    },
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnInterruptParams {
    pub session_id: String,
    pub expected_turn_id: String,
}

#[derive(Clone, Copy, Debug, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum ShellCommandAction {
    Run,
    Interrupt,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SessionShellCommandParams {
    pub session_id: String,
    pub command: Option<String>,
    pub cwd: Option<String>,
    pub timeout_seconds: Option<f64>,
    pub operation_id: Option<String>,
    pub action: ShellCommandAction,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FeedbackShouldShowParams {
    pub session_id: String,
    pub pending_user_messages: u32,
}

#[derive(Clone, Copy, Debug, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum FeedbackAction {
    Asked,
    Given,
    Snoozed,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FeedbackRecordParams {
    pub session_id: String,
    pub action: FeedbackAction,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TelemetryRecordParams {
    pub session_id: String,
    pub name: String,
    pub properties: BTreeMap<String, Value>,
    pub correlate_last_request: bool,
}

/// App-server `NarrationSummarizeParams`; the optional fields go out as `null`,
/// like the server's protocol model serializes them.
#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct NarrationSummarizeParams {
    pub session_id: String,
    pub user_message: String,
    pub assistant_text: String,
    pub error: Option<String>,
    pub message_id: Option<String>,
}

/// `config/effective/read` params (app-server `ConfigEffectiveReadParams`).
#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigEffectiveReadParams {
    pub session_id: String,
}

/// App-server `NarrationSummarizeResponse`: `summary` is absent or null when the
/// server has nothing to speak.
#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NarrationSummarizeResponse {
    #[serde(default)]
    pub summary: Option<String>,
}

// Response / notification params (server -> client). Parsed leniently.

/// Subset of `PublicSessionState` we read; history stays as raw JSON.
#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PublicSessionState {
    pub event_id: u64,
    pub session: PublicSession,
    #[serde(default)]
    pub history: Option<Vec<Value>>,
    /// Oldest returned entry id while older history remains on the server.
    #[serde(default)]
    pub history_before_cursor: Option<String>,
    #[serde(default)]
    pub turns: Option<Vec<Value>>,
    #[serde(default)]
    pub turn_queue: Option<crate::server::PublicTurnQueue>,
    /// Provider retry in flight (app-server `PublicRetryState`); `None` when idle.
    #[serde(default)]
    pub retrying: Option<serde::de::IgnoredAny>,
    /// Child (subagent) sessions in creation order.
    #[serde(default)]
    pub child_sessions: Vec<crate::server::PublicChildSession>,
    /// The session's background processes.
    #[serde(default, deserialize_with = "crate::utils::json::lenient")]
    pub background_processes: Vec<crate::server::PublicBackgroundProcess>,
    #[serde(default)]
    pub active_callbacks: Option<Vec<Value>>,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TokenUsage {
    #[serde(default)]
    pub input_tokens: u64,
    #[serde(default)]
    pub output_tokens: u64,
    #[serde(default)]
    pub total_tokens: u64,
}

/// `PublicSessionWorktree`: the managed worktree a session runs in, as the
/// session state reports it (additive; absent on older servers).
#[derive(Debug, Clone, PartialEq, Eq, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PublicSessionWorktree {
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub branch: String,
    #[serde(default)]
    pub path: String,
    #[serde(default)]
    pub created: bool,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PublicSession {
    pub id: String,
    #[serde(default)]
    pub title: Option<String>,
    #[serde(default)]
    pub cwd: Option<String>,
    // Boxed: the state rides CommandEvent, whose variant sizes clippy bounds.
    #[serde(default)]
    pub worktree: Option<Box<PublicSessionWorktree>>,
    #[serde(default)]
    pub token_usage: Option<TokenUsage>,
    /// Omitted while the session has no goal.
    #[serde(default, deserialize_with = "super::proto_goal::lenient_goal")]
    pub goal: Option<Box<super::proto_goal::PublicGoal>>,
    // Boxed like `worktree`: the state rides `UiEvent`, whose variant sizes clippy bounds.
    #[serde(default)]
    pub status: Option<Box<PublicSessionStatus>>,
    /// The session's scheduled loops.
    #[serde(default, deserialize_with = "crate::utils::json::lenient")]
    pub loops: Vec<ScheduledLoop>,
}

/// `ScheduledLoop`: a recurring prompt the session sends itself.
#[derive(Debug, Clone, PartialEq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ScheduledLoop {
    pub id: String,
    /// The prompt it sends; its first line is the loop's title.
    pub prompt: String,
    #[serde(default)]
    pub interval_seconds: Option<u64>,
    /// A five-field cron expression in the machine's local timezone.
    #[serde(default)]
    pub cron: Option<String>,
    /// Unix seconds of the next run.
    pub next_fire_at: f64,
    /// Never runs until resumed.
    #[serde(default)]
    pub paused: bool,
}

/// `PublicSessionStatus`: only the turn a running or blocked session is on is read.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PublicSessionStatus {
    #[serde(default)]
    pub active_turn_id: Option<String>,
}

/// A history entry, typed by its `type` discriminator (app-server `PublicHistoryEntry`).
#[derive(Debug, Clone, Deserialize)]
#[serde(tag = "type", rename_all = "lowercase")]
pub enum HistoryEntry {
    Message(MessageEntry),
    Reasoning(ReasoningEntry),
    Effect(Box<EffectEntry>),
    Callback(CallbackEntry),
    Checkpoint(CheckpointEntry),
    Notice(NoticeEntry),
    #[serde(rename = "agent_result")]
    AgentResult(super::AgentResultEntry),
    /// Client-owned marker mounted after a cancelled turn; never sent by the server.
    Interrupt(InterruptEntry),
    #[serde(other)]
    Unknown,
}

/// Whether a stored entry `Value` is a user message steered into the running turn.
pub fn is_steer(entry: &Value) -> bool {
    entry["source"] == "turn_steer"
}

/// Whether a stored entry `Value` is a draft that never became the answer: one a
/// hook sent back or rejected. An interrupted answer counts, partial as it is.
pub fn is_discarded_draft(entry: &Value) -> bool {
    entry["outcome"]["type"] == "discarded" && entry["outcome"]["cause"] != "interrupt"
}

impl HistoryEntry {
    /// Parse a stored entry `Value`; unknown or invalid shapes render as `Unknown`.
    pub fn from_value(value: &Value) -> Self {
        Self::deserialize(value).unwrap_or(Self::Unknown)
    }

    /// `generation_status == "in_progress"`: the entry is still streaming.
    pub fn in_progress(&self) -> bool {
        matches!(self.generation_status(), Some("in_progress"))
    }

    fn generation_status(&self) -> Option<&str> {
        match self {
            Self::Message(e) => e.generation_status.as_deref(),
            Self::Reasoning(e) => e.generation_status.as_deref(),
            Self::Effect(e) => e.generation_status.as_deref(),
            Self::Callback(e) => e.generation_status.as_deref(),
            Self::Checkpoint(e) => e.generation_status.as_deref(),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MessageEntry {
    #[serde(default)]
    pub generation_status: Option<String>,
    #[serde(default = "assistant_role")]
    pub role: String,
    #[serde(default)]
    pub source: Option<String>,
    #[serde(default, deserialize_with = "crate::utils::json::lenient")]
    pub content: Vec<MessageContent>,
    #[serde(default)]
    pub user_display_content: Option<serde_json::Value>,
}

impl MessageEntry {
    /// The text blocks joined with `separator`.
    pub fn text(&self, separator: &str) -> String {
        let texts = self.content.iter().filter_map(|content| match content {
            MessageContent::Text { text } => Some(text.as_str()),
            _ => None,
        });
        texts.collect::<Vec<_>>().join(separator)
    }
}

fn assistant_role() -> String {
    "assistant".into()
}

#[derive(Debug, Clone, Deserialize)]
#[serde(tag = "type", rename_all = "lowercase")]
pub enum MessageContent {
    Text {
        text: String,
    },
    Image {
        attachment: ImageAttachment,
    },
    #[serde(other)]
    Other,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReasoningEntry {
    #[serde(default)]
    pub generation_status: Option<String>,
    #[serde(default)]
    pub text: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CallbackEntry {
    #[serde(default)]
    pub generation_status: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CheckpointEntry {
    #[serde(default)]
    pub generation_status: Option<String>,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub message: Option<String>,
    #[serde(default)]
    pub details: Value,
}

#[derive(Debug, Clone, Deserialize)]
pub struct NoticeEntry {
    #[serde(default)]
    pub level: String,
    #[serde(default)]
    pub message: String,
    // Boxed: notices ride `HistoryEntry`, whose variant sizes clippy bounds.
    #[serde(default)]
    pub detail: Option<Box<NoticeDetail>>,
    #[serde(default, rename = "createdAt")]
    pub created_at: Option<u64>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct NoticeDetail {
    #[serde(default)]
    pub kind: Option<String>,
    #[serde(default)]
    pub content: Option<String>,
    /// `HookNoticeDetail`: where the hook runs and which tool call it pairs with.
    #[serde(default)]
    pub scope: Option<String>,
    #[serde(default, rename = "toolCallId")]
    pub tool_call_id: Option<String>,
    #[serde(default, rename = "hookName")]
    pub hook_name: Option<String>,
    /// `ok` / `warning` / `error`; absent means warning.
    #[serde(default)]
    pub status: Option<String>,
    /// `ScheduledLoopFiredNoticeDetail`: the loop whose prompt started this turn.
    #[serde(default, rename = "loopId")]
    pub loop_id: Option<String>,
    /// `GoalNoticeDetail`: what happened to the goal; `status` holds the goal status.
    #[serde(default)]
    pub event: Option<String>,
    #[serde(default)]
    pub objective: Option<String>,
    #[serde(default)]
    pub continuation: Option<u64>,
    #[serde(default, rename = "tokensUsed")]
    pub tokens_used: Option<u64>,
    #[serde(default, rename = "tokenBudget")]
    pub token_budget: Option<u64>,
    #[serde(default, rename = "timeUsedSeconds")]
    pub time_used_seconds: Option<u64>,
    // Boxed: notices ride `HistoryEntry`, whose variant sizes clippy bounds.
    #[serde(default, deserialize_with = "super::proto_goal::lenient_cost")]
    pub cost: Option<Box<super::proto_goal::GoalCost>>,
    #[serde(
        default,
        rename = "costBudgetUsd",
        deserialize_with = "super::proto_goal::lenient_usd"
    )]
    pub cost_budget_usd: Option<f64>,
    #[serde(default, rename = "reachedBudget")]
    pub reached_budget: Option<super::proto_goal::ReachedBudget>,
}

/// `workspace/git/worktrees/remove` params. `force`, `deleteBranch`, and
/// `inspect` stay off the wire unless set, so an older app-server
/// (`extra="forbid"`) accepts the non-force probe (ADR 0014).
#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct WorktreeRemoveParams {
    pub cwd: String,
    #[serde(skip_serializing_if = "is_false")]
    pub force: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub delete_branch: Option<bool>,
    #[serde(skip_serializing_if = "is_false")]
    pub inspect: bool,
}

fn is_false(value: &bool) -> bool {
    !*value
}

/// `workspace/git/worktrees/remove` response, parsed leniently: a kept
/// worktree is a normal outcome the caller renders, not a fault.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorktreeRemoveResponse {
    #[serde(default)]
    pub outcome: String,
    #[serde(default)]
    pub branch_deleted: bool,
    #[serde(default)]
    pub reasons: Vec<String>,
    #[serde(default)]
    pub branch_created: Option<bool>,
    /// How many other sessions hold the worktree (the asking session's own
    /// holder discounted); additive, absent on an older app-server.
    #[serde(default)]
    pub holders: Option<u32>,
}

/// `workspace/trust/untrustedConfig` response (app-server `WorkspaceUntrustedConfigResponse`).
#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceUntrustedConfigResponse {
    #[serde(default)]
    pub dirs: Vec<String>,
    #[serde(default)]
    pub settings_path: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct InterruptEntry {
    /// The live `/retry` offer covers this marker.
    #[serde(default)]
    pub retryable: bool,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FeedbackShouldShowResponse {
    pub show: bool,
    #[serde(default)]
    pub snooze_duration_seconds: Option<u64>,
}

#[cfg(test)]
mod tests;
