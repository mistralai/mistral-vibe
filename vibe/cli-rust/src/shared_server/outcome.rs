//! How a connect attempt ended: the fallback line (D6) and the connection telemetry event.

use std::collections::BTreeMap;

use serde_json::{json, Value};

use super::hello::{CHECK_FAILED, OVERLOADED};

/// Why the CLI uses a private server although it asked for the shared one.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum FallbackReason {
    /// The run directory or the Vibe home failed a check.
    RunDirRejected(String),
    /// The socket's peer runs as another user.
    WrongOwner,
    SpawnFailed(String),
    /// Exit 78, with the last line of the server's stderr log when it left one.
    Refused(Option<String>),
    ServerExited(Option<i32>),
    NotResponding,
    /// A hello error: `build_mismatch`, `bad_hello`, `overloaded`, `check_failed`, or a
    /// `not_allowed` reason.
    HelloRefused(String),
    InitializeFailed(String),
    /// `ok`, then the end of the stream before `initialize`, on every server started in turn.
    ClosedBeforeInitialize,
}

impl FallbackReason {
    /// The `reason` property: a closed set, never a path or log text.
    pub fn code(&self) -> String {
        match self {
            Self::RunDirRejected(_) => "run_dir_rejected".into(),
            Self::WrongOwner => "wrong_owner".into(),
            Self::SpawnFailed(_) => "spawn_failed".into(),
            Self::Refused(_) => "refused".into(),
            Self::ServerExited(_) => "server_exited".into(),
            Self::NotResponding => "not_responding".into(),
            // CLIs built before `overloaded` (VIBE-6939) or `check_failed` (VIBE-7710) existed
            // report them as `not_allowed`.
            Self::HelloRefused(error) => match error.as_str() {
                "build_mismatch"
                | "bad_hello"
                | OVERLOADED
                | CHECK_FAILED
                | "not_vibe_cli"
                | "started_by_a_session" => error.clone(),
                _ => "not_allowed".into(),
            },
            Self::InitializeFailed(_) => "initialize_failed".into(),
            Self::ClosedBeforeInitialize => "closed_before_initialize".into(),
        }
    }

    /// The one visible line, in the startup warnings.
    pub fn line(&self) -> String {
        let why = match self {
            Self::RunDirRejected(detail) => format!("its run directory was refused ({detail})"),
            Self::WrongOwner => "its endpoint is not served by this user's own server".into(),
            Self::SpawnFailed(detail) => {
                format!("the shared app server could not start ({detail})")
            }
            Self::Refused(Some(detail)) => {
                let detail = detail.strip_prefix("Error: ").unwrap_or(detail);
                format!("the shared app server refused to start ({detail})")
            }
            Self::Refused(None) => "the shared app server refused to start".into(),
            Self::ServerExited(Some(code)) => {
                format!("the shared app server exited with code {code}")
            }
            Self::ServerExited(None) => "the shared app server exited".into(),
            Self::NotResponding => {
                "the shared app server did not answer; run `vibe stop --force` if it is stuck"
                    .into()
            }
            Self::HelloRefused(error) if error == OVERLOADED => {
                "the shared app server had too many CLIs to check at once".into()
            }
            Self::HelloRefused(error) if error == CHECK_FAILED => {
                "the shared app server failed while checking this CLI (see vibe.log)".into()
            }
            Self::HelloRefused(error) => {
                format!("the shared app server refused this CLI ({error})")
            }
            Self::InitializeFailed(detail) => {
                format!("the shared app server failed to initialize ({detail})")
            }
            Self::ClosedBeforeInitialize => {
                "the shared app server kept closing the connection before it started".into()
            }
        };
        format!("Using a private app server: {why}.")
    }
}

/// How the connect attempt ended.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Outcome {
    /// A server already answered.
    Connected,
    /// This CLI started the server it connected to.
    Spawned,
    Fallback(FallbackReason),
}

/// One attempt, reported once a session exists.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ConnectReport {
    pub outcome: Outcome,
    pub wait_ms: u64,
}

/// `vibe.shared_app_server.connection.done`: one per launch that asked for the shared server.
pub const EVENT: &str = "vibe.shared_app_server.connection.done";

impl ConnectReport {
    /// The event's properties; `working_sessions` comes from a later hello `status`.
    pub fn properties(&self, working_sessions: Option<u64>) -> BTreeMap<String, Value> {
        let (status, outcome, reason) = match &self.outcome {
            Outcome::Connected => ("success", "connected", None),
            Outcome::Spawned => ("success", "spawned", None),
            Outcome::Fallback(reason) => ("error", "fallback", Some(reason.code())),
        };
        crate::telemetry::bmap(json!({
            "status": status,
            "outcome": outcome,
            "reason": reason,
            "wait_ms": self.wait_ms,
            "os": std::env::consts::OS,
            "working_sessions": working_sessions,
        }))
    }

    pub fn fallback_line(&self) -> Option<String> {
        match &self.outcome {
            Outcome::Fallback(reason) => Some(reason.line()),
            _ => None,
        }
    }
}
