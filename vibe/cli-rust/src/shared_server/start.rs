//! The interactive TUI's app server: the shared one when its gates hold, else a private child.

use std::path::PathBuf;
use std::sync::Arc;

use anyhow::Result;
use tokio::sync::{mpsc, watch};

use super::{gates, ConnectReport};
use crate::server::{Client, Launch, Notification, ServerHandle};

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
}

/// What the startup reports once a session exists: the line (D6) and the event.
pub struct SharedLaunch {
    pub report: ConnectReport,
    pub build: String,
    /// The shared server's socket, which a hello `status` asks for its working sessions.
    pub socket: Option<PathBuf>,
}

/// Connect to the shared server when this launch may, else spawn a private child as before.
/// `stdin_tty`: whether stdin was a terminal when the process started, before a piped prompt
/// was read.
pub async fn start_server(launch: &Launch, cwd: &str, stdin_tty: bool) -> Result<Started> {
    let shared = match gates::shared_build_from_process(stdin_tty) {
        Ok(build) => {
            #[cfg(unix)]
            {
                let attempted = super::connect(launch, &build, cwd).await;
                let shared = SharedLaunch {
                    report: attempted.report,
                    build,
                    socket: attempted.socket,
                };
                if let Some(connection) = attempted.connection {
                    return Ok(Started {
                        client: Arc::new(connection.client),
                        server: ServerHandle::Shared,
                        notifications: connection.notifications,
                        crash_rx: connection.crash_rx,
                        pre_initialized: Some(connection.server_version),
                        shared: Some(shared),
                    });
                }
                Some(shared)
            }
            #[cfg(not(unix))]
            {
                let _ = (build, cwd);
                None
            }
        }
        Err(reason) => {
            tracing::debug!(reason, "private app server");
            None
        }
    };
    let (client, child, notifications, crash_rx) = match Client::spawn(launch.clone()).await {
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
    })
}
