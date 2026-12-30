//! The interactive TUI's app server: the shared one when its gates hold, else a private child.

use std::sync::Arc;

use anyhow::Result;
use tokio::sync::{mpsc, watch};

use super::{gates, ConnectReport, ServerMode, SharedEndpoint};
use crate::server::{ChildHandle, Client, Launch, Notification, ServerHandle};

/// A started app server and its connection, as the TUI loop takes them.
pub struct Started {
    pub client: Arc<Client>,
    pub server: ServerHandle,
    pub notifications: mpsc::Receiver<Notification>,
    pub crash_rx: watch::Receiver<bool>,
    /// The server version of the `initialize` a shared connection already ran.
    pub pre_initialized: Option<String>,
    /// Set when the launch asked for the shared server, whatever the outcome.
    pub shared: Option<SharedLaunch>,
    pub mode: ServerMode,
}

/// What the startup reports once a session exists: the line (D6) and the event.
pub struct SharedLaunch {
    pub report: ConnectReport,
    pub build: String,
    /// The shared server's endpoint, which a hello `status` asks for its working sessions.
    pub endpoint: Option<SharedEndpoint>,
}

/// Connect to the shared server when this launch may, else spawn a private child as before.
/// `stdin_tty`: whether stdin was a terminal when the process started, before a piped prompt
/// was read.
pub async fn start_server(launch: &Launch, cwd: &str, stdin_tty: bool) -> Result<Started> {
    let mut mode = ServerMode::default();
    let shared = match gates::shared_build_from_process(stdin_tty) {
        Ok(build) => {
            let attempted = super::connect(launch, &build, cwd).await;
            let shared = SharedLaunch {
                report: attempted.report,
                build,
                endpoint: attempted.endpoint,
            };
            if let Some(connection) = attempted.connection {
                ServerMode::Shared.tag_crash_reports();
                return Ok(Started {
                    client: Arc::new(connection.client),
                    server: ServerHandle::Shared,
                    notifications: connection.notifications,
                    crash_rx: connection.crash_rx,
                    pre_initialized: Some(connection.server_version),
                    shared: Some(shared),
                    mode: ServerMode::Shared,
                });
            }
            if let Some(code) = shared.report.fallback_code() {
                mode = ServerMode::PrivateFallback(code);
            }
            Some(shared)
        }
        Err(reason) => {
            tracing::debug!(reason, "private app server");
            mode = ServerMode::Private(Some(reason));
            None
        }
    };
    let (client, child, notifications, crash_rx) = match spawn_private(launch.clone(), &mode).await
    {
        Ok(spawned) => spawned,
        Err(error) => {
            crate::startup::failure::log_spawn(&error);
            return Err(error.context("spawn app-server"));
        }
    };
    Ok(Started {
        client: Arc::new(client),
        server: ServerHandle::Process(child),
        notifications,
        crash_rx,
        pre_initialized: None,
        shared,
        mode,
    })
}

/// A private child that knows `mode`, the crash reports tagged with it first, so a failed
/// spawn's report carries it too.
pub async fn spawn_private(
    launch: Launch,
    mode: &ServerMode,
) -> Result<(
    Client,
    ChildHandle,
    mpsc::Receiver<Notification>,
    watch::Receiver<bool>,
)> {
    mode.tag_crash_reports();
    let env = mode.child_env();
    let env: Vec<(&str, &str)> = env.iter().map(|(k, v)| (*k, v.as_str())).collect();
    Client::spawn_with_env(launch, &env).await
}
