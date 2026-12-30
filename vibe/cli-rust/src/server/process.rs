//! Async JSON-RPC client over the Vibe app-server stdio transport.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, AtomicU8, Ordering};
use std::sync::{Arc, Mutex};

use anyhow::{anyhow, bail, Result};
use serde_json::Value;
use tokio::sync::{mpsc, oneshot, watch};

use super::child::ChildHandle;
pub use super::pending::Pending;
use crate::server::Request;
use crate::server::RpcError;

mod initialized;
mod replay;
mod stub;
mod wire;

pub(crate) use wire::write_lines;
pub use wire::Writer;

/// Maximum notifications buffered (channel capacity). A full channel backpressures the reader.
pub(crate) const MAX_PENDING_NOTIFICATIONS: usize = 512;

/// A server -> client notification (method + params); the reducer lives in the TUI.
#[derive(Debug, Clone)]
pub struct Notification {
    pub method: String,
    pub params: Value,
}

/// The session the deny path falls back to when a callback omits `sessionId`.
pub type ActiveSession = Arc<Mutex<Option<String>>>;

#[derive(Debug)]
pub enum RequestFailure {
    Rpc(RpcError),
    AppServerClosed,
    /// The response exceeded `MAX_FRAME` (its size in bytes) and was dropped.
    FrameTooLarge(usize),
}

impl RequestFailure {
    pub fn is_invalid_params(&self) -> bool {
        let Self::Rpc(error) = self else {
            return false;
        };
        error.code.as_str() == Some("invalid_params") || error.code.as_i64() == Some(-32602)
    }

    pub fn is_not_found(&self) -> bool {
        matches!(self, Self::Rpc(error) if error.code.as_str() == Some("not_found"))
    }

    /// The callback is settled or unknown, so no answer can reach it.
    pub fn is_callback_gone(&self) -> bool {
        self.is_not_found()
            || matches!(
                self,
                Self::Rpc(error)
                    if matches!(error.code.as_str(), Some("callback_closed" | "conflict"))
            )
    }
}

impl std::fmt::Display for RequestFailure {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Rpc(error) => write!(formatter, "[{}] {}", error.code(), error.message),
            Self::AppServerClosed => formatter.write_str("app-server closed"),
            Self::FrameTooLarge(len) => {
                write!(formatter, "app-server response too large ({len} bytes)")
            }
        }
    }
}

impl std::error::Error for RequestFailure {}

/// The CLI auth mechanism the server bound to this connection (from
/// `initialize.cliAuthMechanism` and updated on explicit `setup/*` switches).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum CliAuthMechanism {
    ApiKey = 1,
    Oidc = 2,
}

impl CliAuthMechanism {
    pub fn from_wire(value: &str) -> Option<Self> {
        match value {
            "api_key" => Some(Self::ApiKey),
            "oidc" => Some(Self::Oidc),
            other => {
                tracing::debug!(
                    cli_auth_mechanism = other,
                    "ignoring unrecognized cliAuthMechanism value"
                );
                None
            }
        }
    }

    fn from_u8(raw: u8) -> Option<Self> {
        match raw {
            1 => Some(Self::ApiKey),
            2 => Some(Self::Oidc),
            _ => None,
        }
    }
}

/// Handle to a running app-server, with cloneable senders for requests.
pub struct Client {
    next_id: Arc<AtomicU64>,
    to_writer: mpsc::UnboundedSender<Option<String>>,
    pending: Pending,
    notif_tx: mpsc::Sender<Notification>,
    shutdown_requested: Arc<AtomicBool>,
    /// When true, server callbacks are denied instead of forwarded (headless).
    deny_callbacks: Arc<AtomicBool>,
    active_session: ActiveSession,
    replay_drained: AtomicU64,
    /// The app-server's own pid, from `initialize`'s `processId`; 0 before it.
    server_pid: AtomicU32,
    /// Server-bound CLI auth mechanism: 0 unset, 1 `api_key`, 2 `oidc`.
    cli_auth_mechanism: AtomicU8,
    /// The `!` shell's quoting syntax from `initialize`: 0 unnamed, else `ShellSyntax`.
    shell_syntax: AtomicU8,
    /// The `reason` of the `server/closing` the reader got, before the end of stream.
    closing: super::reader::Closing,
}

/// How to launch the backend; defaults to `uv run --quiet --python
/// cpython>=3.12+gil vibe-app-server`.
#[derive(Clone)]
pub struct Launch {
    pub program: String,
    pub args: Vec<String>,
    pub cwd: Option<PathBuf>,
}

/// Params always passed to the app-server, whatever program launches it, so a
/// wheel install and a source checkout run the same backend. `--cli-plugins`
/// loads the CLI's own built-in plugin (`vibe-cli`), which other clients of the
/// app server do not get.
pub const DEFAULT_APP_SERVER_ARGS: &[&str] = &["--cli-plugins"];

/// Tells the app-server not to load the target runtime before serving, for a
/// command that opens no Session.
pub const NO_TARGET_PRELOAD_ARG: &str = "--no-target-preload";

impl Launch {
    /// The same launch, for a command that opens no Session.
    pub fn without_target_preload(mut self) -> Self {
        self.args.push(NO_TARGET_PRELOAD_ARG.to_owned());
        self
    }
}

/// uv python request forcing a GIL build of a supported CPython: uv may select a
/// free-threaded build, for which the locked dependencies ship no wheels.
pub const UV_PYTHON_REQUEST: &str = "cpython>=3.12+gil";

impl Default for Launch {
    fn default() -> Self {
        // Source checkout: run the app-server through uv from the project root.
        Self {
            program: "uv".into(),
            args: [
                "run",
                "--quiet",
                "--python",
                UV_PYTHON_REQUEST,
                "vibe-app-server",
            ]
            .into_iter()
            .map(str::to_owned)
            .chain(DEFAULT_APP_SERVER_ARGS.iter().map(|s| (*s).to_owned()))
            .collect(),
            cwd: None,
        }
    }
}

impl Client {
    /// Spawn the backend and wire up reader/writer tasks; caller drives the handshake.
    pub async fn spawn(
        launch: Launch,
    ) -> Result<(
        Client,
        ChildHandle,
        mpsc::Receiver<Notification>,
        watch::Receiver<bool>,
    )> {
        Self::spawn_with_env(launch, &[]).await
    }

    /// `spawn`, with `extra` added to the child's environment.
    pub async fn spawn_with_env(
        launch: Launch,
        extra: &[(&str, &str)],
    ) -> Result<(
        Client,
        ChildHandle,
        mpsc::Receiver<Notification>,
        watch::Receiver<bool>,
    )> {
        use crate::observability::sentry::{dsn, CRASH_REPORT_DSN_ENV};
        let dsn = dsn();
        let env: Vec<_> = dsn
            .iter()
            .map(|dsn| (CRASH_REPORT_DSN_ENV, dsn.as_str()))
            .chain(extra.iter().copied())
            .collect();
        let (child, stdin, stdout) = ChildHandle::launch(&launch, &[], &env)?;
        let (to_writer, writer_rx) = mpsc::unbounded_channel::<Option<String>>();
        // Single owner of stdin, so frame order follows event-handling order.
        wire::write_lines(stdin, writer_rx);
        let (client, notif_rx, crash_rx) = Client::wire(stdout, to_writer);
        Ok((client, child, notif_rx, crash_rx))
    }

    /// Send a typed request and await its result payload.
    pub async fn request(&self, method: &str, params: Value) -> Result<Value> {
        if method == crate::server::method::SESSION_STOP {
            self.shutdown_requested.store(true, Ordering::Relaxed);
        }
        let rx = self.send_now(method, params)?;
        match rx.await {
            Ok(Ok(value)) => Ok(value),
            Ok(Err(error)) => Err(anyhow::Error::new(error).context(format!("{method} failed"))),
            Err(_) => bail!("{method}: response channel dropped"),
        }
    }

    /// Enqueue a request frame now and hand back its response channel, so the
    /// frame order follows event-handling order, not spawned-task poll order.
    pub fn send_now(
        &self,
        method: &str,
        params: Value,
    ) -> Result<oneshot::Receiver<Result<Value, RequestFailure>>> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let rx = self.pending.register(id);
        let frame = serde_json::to_string(&Request::call(id, method, params))?;
        self.to_writer
            .send(Some(frame))
            .map_err(|_| anyhow!("writer task gone"))?;
        Ok(rx)
    }

    /// Like `request` but returns the structured `RpcError` (code + data).
    /// The error is a classified value callers inspect, not a chain to carry.
    #[allow(clippy::result_large_err)]
    pub async fn request_err(&self, method: &str, params: Value) -> Result<Value, RpcError> {
        let rx = self
            .send_now(method, params)
            .map_err(|error| RpcError::synthetic("send", &error.to_string()))?;
        match rx.await {
            Ok(Ok(value)) => Ok(value),
            Ok(Err(RequestFailure::Rpc(error))) => Err(error),
            Ok(Err(RequestFailure::AppServerClosed)) => {
                Err(RpcError::synthetic("transport", "app-server closed"))
            }
            Ok(Err(failure @ RequestFailure::FrameTooLarge(_))) => {
                Err(RpcError::synthetic("transport", &failure.to_string()))
            }
            Err(_) => Err(RpcError::synthetic("transport", "response channel dropped")),
        }
    }

    /// A clone of the notification sender, so a client-side generator (e.g. the
    /// `/stress` firehose) can inject frames through the same reducer path real
    /// server notifications take.
    pub fn notif_sender(&self) -> mpsc::Sender<Notification> {
        self.notif_tx.clone()
    }

    /// When true, server `callback/call` requests are denied (headless mode).
    pub fn set_deny_callbacks(&self, deny: bool) {
        self.deny_callbacks.store(deny, Ordering::Relaxed);
    }

    /// The session the deny path substitutes when a callback omits `sessionId`.
    pub async fn set_active_session(&self, id: &str) {
        *self
            .active_session
            .lock()
            .unwrap_or_else(|err| err.into_inner()) = Some(id.to_owned());
    }

    /// Fire-and-forget notification (e.g. `initialized`).
    pub async fn notify(&self, method: &str, params: Value) -> Result<()> {
        let frame = serde_json::to_string(&Request::notify(method, params))?;
        self.to_writer
            .send(Some(frame))
            .map_err(|_| anyhow!("writer task gone"))?;
        Ok(())
    }

    /// Whether this client asked the server to stop, so its closing is expected.
    pub fn is_shutting_down(&self) -> bool {
        self.shutdown_requested.load(Ordering::Relaxed)
    }

    /// Close the transport after queued frames: a private server exits, a shared one drops this client.
    pub async fn close_stdin(&self) {
        self.shutdown_requested.store(true, Ordering::Relaxed);
        let _ = self.to_writer.send(None);
    }

    pub fn close_on_drop(&self) -> ClosesOnDrop {
        ClosesOnDrop {
            to_writer: Some(self.to_writer.clone()),
            shutdown_requested: Arc::clone(&self.shutdown_requested),
        }
    }
}

pub struct ClosesOnDrop {
    to_writer: Option<mpsc::UnboundedSender<Option<String>>>,
    shutdown_requested: Arc<AtomicBool>,
}

impl ClosesOnDrop {
    pub fn keep(mut self) {
        self.to_writer = None;
    }
}

impl Drop for ClosesOnDrop {
    fn drop(&mut self) {
        if let Some(to_writer) = self.to_writer.take() {
            self.shutdown_requested.store(true, Ordering::Relaxed);
            let _ = to_writer.send(None);
        }
    }
}
