//! How a connect attempt ended: the fallback line (D6) and the connection telemetry event.

use std::collections::BTreeMap;

use serde_json::{json, Value};

use super::hello::{CHECK_FAILED, CHECK_TIMED_OUT, OVERLOADED};

/// Why the CLI uses a private server although it asked for the shared one.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum FallbackReason {
    /// The run directory or the Vibe home failed a check.
    RunDirRejected(String),
    /// The socket's peer runs as another user.
    WrongOwner,
    /// The system's message for the line, and its cause for the event.
    SpawnFailed(String, SpawnError),
    /// Exit 78, with the last line of the server's stderr log when it left one.
    Refused(Option<String>),
    ServerExited(Option<i32>),
    NotResponding,
    /// A hello error: `build_mismatch`, `bad_hello`, `overloaded`, `check_failed`,
    /// `check_timed_out`, or a `not_allowed` reason.
    HelloRefused(String),
    InitializeFailed(String),
    /// `ok`, then the end of the stream before `initialize`, on every server started in turn.
    ClosedBeforeInitialize,
}

/// Why the server could not start, for the event: never the system's message.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SpawnError {
    /// `CreateProcess` refused the breakaway from this CLI's job, with its OS code (D16).
    BreakawayDenied(i32),
    /// The server started, but a job further out still held it (D16).
    HeldByJob,
    /// Whether the started server was in a job could not be read, with that call's OS code.
    JobUnknown(Option<i32>),
    /// The OS refused the start, or a later step of it, with this error code.
    Os(i32),
    /// Another failure, such as an unexpected suspend count.
    Other,
}

impl SpawnError {
    /// The `error_type` and `os_error_code` properties.
    pub fn properties(self) -> (&'static str, Option<i32>) {
        match self {
            Self::BreakawayDenied(code) => ("breakaway_denied", Some(code)),
            Self::HeldByJob => ("held_by_job", None),
            Self::JobUnknown(code) => ("job_unknown", code),
            Self::Os(code) => ("os_error", Some(code)),
            Self::Other => ("other", None),
        }
    }
}

impl FallbackReason {
    /// The `reason` property: a closed set, never a path or log text.
    pub fn code(&self) -> String {
        match self {
            Self::RunDirRejected(_) => "run_dir_rejected".into(),
            Self::WrongOwner => "wrong_owner".into(),
            Self::SpawnFailed(..) => "spawn_failed".into(),
            Self::Refused(_) => "refused".into(),
            Self::ServerExited(_) => "server_exited".into(),
            Self::NotResponding => "not_responding".into(),
            // CLIs built before `overloaded` (VIBE-6939), `check_failed` (VIBE-7710) or
            // `check_timed_out` existed report them as `not_allowed`.
            Self::HelloRefused(error) => match error.as_str() {
                "build_mismatch"
                | "bad_hello"
                | OVERLOADED
                | CHECK_FAILED
                | CHECK_TIMED_OUT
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
        format!("Using a private app server: {}.", self.why())
    }

    /// Why no shared server was reached, as a clause.
    pub fn why(&self) -> String {
        match self {
            Self::RunDirRejected(detail) => format!("its run directory was refused ({detail})"),
            Self::WrongOwner => "its endpoint is not served by this user's own server".into(),
            Self::SpawnFailed(detail, _) => {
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
            Self::HelloRefused(error) if error == CHECK_TIMED_OUT => {
                "the shared app server took too long to check this CLI (see vibe.log)".into()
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
        }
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
        let (error_type, os_error_code) = match &self.outcome {
            Outcome::Fallback(FallbackReason::SpawnFailed(_, error)) => {
                let (kind, code) = error.properties();
                (Some(kind), code)
            }
            _ => (None, None),
        };
        crate::telemetry::bmap(json!({
            "status": status,
            "outcome": outcome,
            "reason": reason,
            "error_type": error_type,
            "os_error_code": os_error_code,
            "wait_ms": self.wait_ms,
            "os": std::env::consts::OS,
            "working_sessions": working_sessions,
        }))
    }

    /// The fallback reason code; None when connected or spawned.
    pub fn fallback_code(&self) -> Option<String> {
        match &self.outcome {
            Outcome::Fallback(reason) => Some(reason.code()),
            _ => None,
        }
    }

    pub fn fallback_line(&self) -> Option<String> {
        match &self.outcome {
            Outcome::Fallback(reason) => Some(reason.line()),
            _ => None,
        }
    }
}
