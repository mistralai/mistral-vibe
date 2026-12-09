//! One launch's connect: key, run directory, election, then `initialize` with this CLI's environment.

use std::path::{Path, PathBuf};
use std::time::Duration;

use tokio::sync::{mpsc, watch};

use super::{elect, environment, host_ids, key, run_dir, spawn};
use super::{ConnectReport, FallbackReason, Outcome};
use crate::clock;
use crate::server::{Client, Launch, Notification, RequestFailure};

/// How many times a server that answers `ok` then closes is replaced before falling back.
const MAX_RESTARTS: u32 = 2;

/// A shared connection, initialized with this CLI's environment.
pub struct SharedConnection {
    pub client: Client,
    pub notifications: mpsc::Receiver<Notification>,
    pub crash_rx: watch::Receiver<bool>,
    pub server_version: String,
}

/// One launch's attempt: the connection, or none and a private server instead.
pub struct Attempted {
    pub connection: Option<SharedConnection>,
    pub report: ConnectReport,
    /// The socket a later hello `status` asks for the working sessions.
    pub socket: Option<PathBuf>,
}

/// Connect to the shared server of `build`, starting it if needed; never fails, it falls back.
pub async fn connect(launch: &Launch, build: &str, cwd: &str) -> Attempted {
    let started = clock::real_now();
    let result = connect_inner(launch, build, cwd).await;
    let wait_ms = clock::real_now().duration_since(started).as_millis() as u64;
    match result {
        Ok((connection, outcome, socket)) => {
            tracing::info!(
                ?outcome,
                wait_ms,
                build,
                socket = %socket.display(),
                "connected to the shared app server"
            );
            Attempted {
                connection: Some(connection),
                report: ConnectReport { outcome, wait_ms },
                socket: Some(socket),
            }
        }
        Err(reason) => {
            tracing::warn!(
                ?reason,
                wait_ms,
                build,
                "shared app server unavailable; private server"
            );
            Attempted {
                connection: None,
                report: ConnectReport {
                    outcome: Outcome::Fallback(reason),
                    wait_ms,
                },
                socket: None,
            }
        }
    }
}

async fn connect_inner(
    launch: &Launch,
    build: &str,
    cwd: &str,
) -> Result<(SharedConnection, Outcome, PathBuf), FallbackReason> {
    // SAFETY: geteuid has no preconditions.
    let euid = unsafe { libc::geteuid() };
    let vibe_home = resolved_vibe_home()
        .ok_or_else(|| FallbackReason::RunDirRejected("no Vibe home".into()))?;
    let endpoint = endpoint_for(build, &vibe_home, euid);
    run_dir::prepare(&endpoint.run_dir, &vibe_home, euid)
        .map_err(FallbackReason::RunDirRejected)?;
    // A source checkout's `uv run` resolves its project from its folder; an install needs none.
    let spawn_cwd = match std::env::var_os("VIBE_APP_SERVER_CWD") {
        Some(_) => launch
            .cwd
            .clone()
            .unwrap_or_else(|| endpoint.run_dir.clone()),
        None => endpoint.run_dir.clone(),
    };
    let environment = environment::current(cwd);
    let deadline = clock::real_now() + elect::SPAWN_DEADLINE;
    let election = elect::Election {
        endpoint: &endpoint,
        build,
        spawn: spawn::SpawnParams {
            launch,
            build,
            run_dir: &endpoint.run_dir,
            vibe_home: &vibe_home,
            cwd: &spawn_cwd,
        },
        deadline,
    };
    let mut restarts = 0;
    loop {
        let found = elect::find_or_start(&election).await?;
        let outcome = elect::outcome(&found);
        let (client, notifications, crash_rx) = Client::over_stream(found.stream);
        let wait = deadline
            .saturating_duration_since(clock::real_now())
            .max(Duration::from_secs(1));
        let initialized = tokio::time::timeout(
            wait,
            crate::startup::initialize_connection_with(&client, Some(&environment)),
        )
        .await;
        // A connection left unused would stay open on the shared server for the CLI's lifetime:
        // the reader task keeps the writer alive, so dropping the client does not close it.
        if !matches!(initialized, Ok(Ok(_))) {
            client.close_stdin().await;
        }
        match initialized {
            Ok(Ok(server_version)) => {
                let connection = SharedConnection {
                    client,
                    notifications,
                    crash_rx,
                    server_version,
                };
                return Ok((connection, outcome, endpoint.socket()));
            }
            // `ok`, then the end of the stream: the server started draining, so start a new one,
            // though not forever when each one closes (a crash on `initialize`, say). Past the
            // deadline the election still attaches to a server that answers; it only starts none.
            Ok(Err(error)) if is_closed(&error) => {
                restarts += 1;
                if restarts > MAX_RESTARTS {
                    return Err(FallbackReason::ClosedBeforeInitialize);
                }
                tracing::debug!("shared app server closed before initialize; starting a new one");
            }
            Ok(Err(error)) => {
                return Err(FallbackReason::InitializeFailed(elect::clean(&format!(
                    "{error:#}"
                ))))
            }
            // It answered its hello, so it is not stuck: no `vibe stop --force` hint.
            Err(_) => {
                return Err(FallbackReason::InitializeFailed(format!(
                    "no answer within {}s",
                    wait.as_secs()
                )))
            }
        }
    }
}

/// The key and run directory of `build` for this user and Vibe home (already resolved).
pub fn endpoint_for(build: &str, vibe_home: &Path, euid: u32) -> run_dir::Endpoint {
    let key = key::rendezvous_key(&key::KeyFields {
        user: &euid.to_string(),
        vibe_home: &vibe_home.to_string_lossy(),
        build,
        machine_id: &host_ids::machine_id(),
        boot_id: &host_ids::boot_id(),
        mount_namespace: &key::mount_namespace(),
    });
    let local = run_dir::is_local_fs(vibe_home);
    let run_dir = run_dir::choose_run_dir(vibe_home, &key, euid, local);
    run_dir::Endpoint { run_dir, key }
}

/// `VIBE_HOME` resolved as the server resolves it (`Path.resolve`, Python's `realpath`).
pub fn resolved_vibe_home() -> Option<PathBuf> {
    let home = crate::utils::paths::expand_tilde(&crate::utils::paths::vibe_home()?);
    // Only a relative home needs the working directory, which may be gone or unreadable.
    let cwd = if home.is_absolute() {
        PathBuf::from("/")
    } else {
        std::env::current_dir().ok()?
    };
    Some(key::py_realpath(&home, &cwd))
}

/// Whether `initialize` failed because the connection ended, not because the server refused it.
fn is_closed(error: &anyhow::Error) -> bool {
    error.chain().any(|cause| {
        matches!(
            cause.downcast_ref::<RequestFailure>(),
            Some(RequestFailure::AppServerClosed)
        ) || matches!(
            cause.to_string().as_str(),
            "writer task gone" | "initialize: response channel dropped"
        )
    })
}
