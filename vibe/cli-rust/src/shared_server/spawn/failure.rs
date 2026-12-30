//! Why the shared app server could not start: the fallback line and the event's cause.

use crate::shared_server::outcome::{FallbackReason, SpawnError};

/// What to do with a server started suspended, given whether it is still in a job.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SuspendedStart {
    Resume,
    /// Still in a job, or unknown: the job would end it with this terminal, so it never runs (D16).
    Abandon(StillInJob),
}

/// Why a started server was ended before it ran.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StillInJob {
    /// An outer job that refused breakaway kept it, while the immediate one allowed it.
    Held,
    /// `IsProcessInJob` failed, with its OS code.
    Unknown(Option<i32>),
}

impl std::fmt::Display for StillInJob {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Held => f.write_str("the started server is still in a job"),
            Self::Unknown(_) => f.write_str("whether the started server is in a job is unknown"),
        }
    }
}

impl std::error::Error for StillInJob {}

/// [`SuspendedStart`] for the answer of `IsProcessInJob(child, NULL)`.
pub fn after_suspended_start(in_job: std::io::Result<bool>) -> SuspendedStart {
    match in_job {
        Ok(false) => SuspendedStart::Resume,
        Ok(true) => SuspendedStart::Abandon(StillInJob::Held),
        Err(error) => SuspendedStart::Abandon(StillInJob::Unknown(error.raw_os_error())),
    }
}

/// The error the start returns for a server it had to end because of `why`.
pub fn still_in_job(why: StillInJob) -> std::io::Error {
    std::io::Error::other(why)
}

/// A start error with its context, and the OS code under it.
#[derive(Debug)]
struct WithOsCode {
    message: String,
    code: i32,
}

impl std::fmt::Display for WithOsCode {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for WithOsCode {}

/// The started server's thread could not be found or resumed: its context, keeping the OS code.
pub fn thread_failure(error: &anyhow::Error) -> std::io::Error {
    let message = format!("{error:#}");
    let code = error
        .chain()
        .find_map(|cause| cause.downcast_ref::<std::io::Error>()?.raw_os_error());
    match code {
        Some(code) => std::io::Error::other(WithOsCode { message, code }),
        None => std::io::Error::other(message),
    }
}

/// Windows' `ERROR_ACCESS_DENIED`, which `CreateProcess` returns when this CLI's job does not
/// allow `CREATE_BREAKAWAY_FROM_JOB`, and also for a server binary it cannot run.
const ERROR_ACCESS_DENIED: i32 = 5;

/// Why the start failed, as the fallback reports it.
pub fn spawn_failure(error: &std::io::Error) -> FallbackReason {
    #[cfg(windows)]
    let breakaway_refused = crate::shared_server::win::job_refuses_breakaway().unwrap_or(false);
    #[cfg(not(windows))]
    let breakaway_refused = false;
    spawn_failure_on(error, breakaway_refused)
}

/// The D16 line: the likely cause, a job that refuses breakaway.
const STAYS_IN_JOB: &str =
    "this terminal's job likely refuses to let it break away, so it would not outlive the terminal";

/// [`spawn_failure`], given whether this CLI's job refuses breakaway. Access denied names the
/// job only then, and a server ended because of a job always; any other cause keeps the
/// system's message.
pub fn spawn_failure_on(error: &std::io::Error, breakaway_refused: bool) -> FallbackReason {
    let inner = error.get_ref();
    if let Some(why) = inner.and_then(|inner| inner.downcast_ref::<StillInJob>()) {
        let cause = match *why {
            StillInJob::Held => SpawnError::HeldByJob,
            StillInJob::Unknown(code) => SpawnError::JobUnknown(code),
        };
        return FallbackReason::SpawnFailed(STAYS_IN_JOB.into(), cause);
    }
    // `CreateProcess`'s own code: a later step's access denied is not the breakaway.
    if breakaway_refused && error.raw_os_error() == Some(ERROR_ACCESS_DENIED) {
        return FallbackReason::SpawnFailed(
            STAYS_IN_JOB.into(),
            SpawnError::BreakawayDenied(ERROR_ACCESS_DENIED),
        );
    }
    let code = error.raw_os_error().or_else(|| {
        inner
            .and_then(|inner| inner.downcast_ref::<WithOsCode>())
            .map(|with| with.code)
    });
    let cause = code.map_or(SpawnError::Other, SpawnError::Os);
    FallbackReason::SpawnFailed(error.to_string(), cause)
}
