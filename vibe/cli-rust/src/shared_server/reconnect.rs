//! Reconnecting a CLI session after its shared app server died or stopped answering: when to
//! try, for how long, and which refusals end it.

mod budget;
mod dial;
mod drive;
mod health;

pub use super::elect::SPAWN_DEADLINE;
pub use budget::{window, Reconnect, ATTEMPT_LIMIT, STABLE_AFTER};
pub use dial::{dial, Landed};
pub use drive::{delay, drive, jitter, Pacer, Progress, RealPacer, MAX_DELAY};
pub use health::{health, Health, NOT_RESPONDING_AFTER};

use super::endpoint::SharedEndpoint;
use super::FallbackReason;
use crate::server::proto_holder::HolderLabel;
use crate::server::request_error::{
    describe, session_held_message, STORE_REQUIRES_NEWER_READER_MESSAGE,
};
use crate::server::RequestFailure;
use crate::startup::StartError;

/// Where this CLI met its shared server: what a new election needs, and the endpoint whose
/// heartbeat tells a stuck server from a busy one.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Target {
    pub build: String,
    pub endpoint: Option<SharedEndpoint>,
}

/// The target of a TUI loop that reached the shared server, from its start; `None` for a private one.
pub fn target_of(
    server: Option<&crate::server::ServerHandle>,
    shared: Option<&super::SharedLaunch>,
) -> Option<Target> {
    let Some(crate::server::ServerHandle::Shared) = server else {
        return None;
    };
    let shared = shared?;
    Some(Target {
        build: shared.build.clone(),
        endpoint: shared.endpoint.clone(),
    })
}

/// Whether a closed connection should reconnect: a crash of the shared server under a saved
/// session, not a stop the server announced with `server/closing`.
pub fn wants(target: bool, crashed: bool, closing: Option<&str>, resumable: bool) -> bool {
    target && crashed && closing.is_none() && resumable
}

/// Why one attempt failed: worth another, a refusal no retry changes, or a refusal that a race
/// in the server's checks may cause once and that is final only once it repeats.
#[derive(Debug, PartialEq, Eq)]
pub enum Failure {
    Retry(String),
    Fatal(String),
    Refused { code: String, reason: String },
}

/// How many attempts in a row a `Failure::Refused` of one code takes to end the reconnect.
pub const REFUSALS_BEFORE_FINAL: u32 = 3;

/// The text while the dead server still holds the session's lease.
pub const LEASE_HELD: &str = "the previous app server still holds this session";

/// A failed `session/resume`. Only refusals no new server changes are final: another live
/// connection holds the session, the session is gone, or it needs a newer Vibe; anything else,
/// a busy lease or a closed connection included, retries while the window lasts.
pub fn classify(error: &anyhow::Error) -> Failure {
    let Some(RequestFailure::Rpc(rpc)) = error.downcast_ref::<RequestFailure>() else {
        return Failure::Retry(describe(error));
    };
    if let Some(holder) = HolderLabel::of_refusal(rpc) {
        return Failure::Fatal(session_held_message(Some(&holder)));
    }
    if rpc.harness_code() == Some("store_requires_newer_reader") {
        return Failure::Fatal(STORE_REQUIRES_NEWER_READER_MESSAGE.to_owned());
    }
    if rpc.code.as_str() == Some("not_found") {
        return Failure::Fatal(describe(error));
    }
    if rpc.is_session_busy() {
        return Failure::Retry(LEASE_HELD.to_owned());
    }
    Failure::Retry(describe(error))
}

/// An election that reached no shared server. Final when this process could never reach one: the
/// endpoint belongs to another user, or the run directory is refused. A hello refused as not a
/// Vibe CLI or as started by a session comes from checks the server reads from `/proc`, which a
/// process ending mid-check fails closed: final only once it repeats. Anything else retries.
pub fn classify_connect(outcome: &super::Outcome) -> Failure {
    let super::Outcome::Fallback(reason) = outcome else {
        return Failure::Retry("the shared app server closed the connection".into());
    };
    match reason {
        FallbackReason::WrongOwner | FallbackReason::RunDirRejected(_) => {
            Failure::Fatal(reason.why())
        }
        FallbackReason::HelloRefused(code)
            if matches!(code.as_str(), "not_vibe_cli" | "started_by_a_session") =>
        {
            Failure::Refused {
                code: code.clone(),
                reason: reason.why(),
            }
        }
        _ => Failure::Retry(reason.why()),
    }
}

/// A failed warm-up `session/start`: a refused login or an invalid config stays refused.
pub fn classify_start(error: StartError) -> Failure {
    match error {
        StartError::Auth(rpc) | StartError::Config(rpc) => Failure::Fatal(rpc.message.clone()),
        StartError::Other(error) => Failure::Retry(describe(&error)),
    }
}
