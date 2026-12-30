//! Background command events: the enum a completed slash command reports to the UI reducer.

use std::future::Future;
use std::sync::Arc;

use serde_json::Value;
use tokio::sync::mpsc;

use crate::app::App;
use crate::input::deliver;
use crate::post_ready::AccountReads;
use crate::server::Client;

/// A completed background slash command, returned to the UI reducer. Exactly one
/// per dispatch, so the reducer can tell when the UI is settled again.
pub enum CommandEvent {
    Plugins(Box<crate::plugins::Event>),
    /// The session's plugins for the `@` popup.
    PluginMentions(Box<crate::completion_manager::plugin_entries::Loaded>),
    TrustedFolders(Box<crate::trusted_folders::Event>),
    Hooks(Box<crate::hooks::Event>),
    Skills(Box<crate::skills_browser::Event>),
    /// The `/context` breakdown read, with the generation it was requested at.
    Context(Box<(u64, crate::context_app::Event)>),
    /// The `/scratchpad` notes read, with the generation it was requested at.
    Scratchpad(Box<(u64, crate::scratchpad::Event)>),
    /// A `/btw` answer, with the number of the question it answers.
    SideQuestion(u64, Result<String, String>),
    /// `/logout` cleared stored credentials; exit the TUI and print this line.
    LoggedOut(String),
    /// A content command's markdown body.
    Result(String),
    /// An action outcome, mounted as a `✓` row.
    Status(String),
    /// The `/status` text, rendered with its exact counts muted.
    AgentStatistics(String),
    Renamed(String),
    /// `/branch` forked the session into a detached copy.
    Branched {
        old_session_id: String,
        new_session_id: String,
        harness: Option<String>,
    },
    Error(String),
    /// A subagent stop the server refused: its turns can be stopped again, and the message says why.
    SubagentStopFailed {
        /// `(child id, turn id)` of each refused stop.
        turns: Vec<(String, String)>,
        message: String,
    },
    Runtime(Value, String),
    VoiceSettings {
        runtime: Value,
        previous_enabled: bool,
        enabling_audio: bool,
    },
    /// The `/proxy-setup` settings read, or why it failed.
    ProxySettings(Result<crate::server::proto_proxy::ProxySettingsView, String>),
    /// The post-ready account and identity reads asked under `model`, for the banner and `/whoami`.
    PostReady {
        model: String,
        reads: Option<AccountReads>,
    },
    /// An `artifacts/list` answer for `session_id`, for the rail's PR item.
    ArtifactsRead {
        session_id: String,
        artifacts: Vec<crate::server::PublicSessionArtifact>,
    },
    /// The `/whoami` reads: identity and account (cached or fetched) and the
    /// `providerAuth/read` view, each `None` when its read failed.
    Whoami {
        model: String,
        reads: Option<AccountReads>,
        auth: Option<Value>,
    },
    /// A manual shell request settled; notifications already carried its output.
    ShellCompleted {
        operation_id: String,
        error: Option<String>,
        /// Whether the model saw the output; false when a turn was running.
        context_injected: bool,
    },
    /// A page of the output the background tasks window shows.
    TaskOutput(Box<crate::tasks_panel::Page>),
    /// The untrusted-config read answered; the warning body, or `None` when the
    /// folders are all acknowledged.
    UntrustedConfig(Option<String>),
    /// A session operation's reply, applied only while that operation is in flight.
    Operation {
        operation: crate::operation::Operation,
        reply: super::reply::Reply,
    },
}

/// The session and the channel a background command answers on; it claims nothing, unlike `reply::begin`.
pub(super) fn dispatch(app: &mut App) -> Option<(String, mpsc::Sender<CommandEvent>)> {
    let session_id = app.session.session_id.clone()?;
    let tx = app.command_tx.clone()?;
    Some((session_id, tx))
}

/// Run `task` for the session off the main thread, delivering its answer as a command event; false without a session.
pub fn spawn_session<E, F, Fut>(app: &App, client: &Arc<Client>, task: F) -> bool
where
    E: Into<CommandEvent> + Send + 'static,
    F: FnOnce(Arc<Client>, String) -> Fut + Send + 'static,
    Fut: Future<Output = E> + Send + 'static,
{
    let Some(session_id) = app.session.session_id.clone() else {
        return false;
    };
    let tx = app.command_tx.clone();
    let client = client.clone();
    crate::work::spawn(async move {
        deliver(tx, task(client, session_id).await).await;
    });
    true
}

impl From<crate::plugins::Event> for CommandEvent {
    fn from(event: crate::plugins::Event) -> Self {
        Self::Plugins(Box::new(event))
    }
}

impl From<crate::trusted_folders::Event> for CommandEvent {
    fn from(event: crate::trusted_folders::Event) -> Self {
        Self::TrustedFolders(Box::new(event))
    }
}

impl From<crate::hooks::Event> for CommandEvent {
    fn from(event: crate::hooks::Event) -> Self {
        Self::Hooks(Box::new(event))
    }
}

impl From<crate::skills_browser::Event> for CommandEvent {
    fn from(event: crate::skills_browser::Event) -> Self {
        Self::Skills(Box::new(event))
    }
}

/// Mounted once a `config/reload` lands.
pub const RELOADED_MESSAGE: &str =
    "Configuration reloaded (includes agent instructions and skills).";

pub fn reload_result(value: Value) -> CommandEvent {
    let text = RELOADED_MESSAGE.to_owned();
    match value.get("runtime") {
        // Keep the `{runtime: ...}` wrapper `apply_runtime_value` reads.
        Some(_) => CommandEvent::Runtime(value, text),
        None => CommandEvent::Status(text),
    }
}
