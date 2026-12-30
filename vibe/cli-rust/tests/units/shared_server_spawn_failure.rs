//! Why the shared app server could not start, as the connection event reports it.

use anyhow::Context;
use vibe_rs::shared_server::spawn::{spawn_failure_on, thread_failure};
use vibe_rs::shared_server::{ConnectReport, FallbackReason, Outcome, SpawnError};

#[test]
fn a_start_failure_without_an_os_code_is_other() {
    let count = std::io::Error::other("unexpected suspend count 2");
    assert_eq!(
        spawn_failure_on(&count, true),
        FallbackReason::SpawnFailed(count.to_string(), SpawnError::Other)
    );
}

#[test]
fn a_thread_that_cannot_be_opened_keeps_its_context_and_os_code() {
    let opened: anyhow::Result<()> =
        Err(std::io::Error::from_raw_os_error(87)).context("open app-server thread");
    let failure = thread_failure(&opened.unwrap_err());
    // Its access denied is not the breakaway's: only `CreateProcess`'s own code names the job.
    let denied: anyhow::Result<()> =
        Err(std::io::Error::from_raw_os_error(5)).context("open app-server thread");
    let FallbackReason::SpawnFailed(line, SpawnError::Os(87)) = spawn_failure_on(&failure, true)
    else {
        panic!("the OS code under the context is kept");
    };
    assert!(line.starts_with("open app-server thread: "), "{line}");
    assert!(matches!(
        spawn_failure_on(&thread_failure(&denied.unwrap_err()), true),
        FallbackReason::SpawnFailed(_, SpawnError::Os(5))
    ));
    let missing = anyhow::anyhow!("suspended app-server thread not found");
    assert!(matches!(
        spawn_failure_on(&thread_failure(&missing), true),
        FallbackReason::SpawnFailed(_, SpawnError::Other)
    ));
}

/// The event says why the start failed with codes only, never the system's message (P6).
#[test]
fn a_failed_start_reports_its_error_type_and_os_error_code() {
    let properties = |error: SpawnError| {
        ConnectReport {
            outcome: Outcome::Fallback(FallbackReason::SpawnFailed("detail".into(), error)),
            wait_ms: 81,
        }
        .properties(None)
    };
    let cases = [
        (SpawnError::BreakawayDenied(5), "breakaway_denied", Some(5)),
        (SpawnError::HeldByJob, "held_by_job", None),
        (SpawnError::JobUnknown(Some(6)), "job_unknown", Some(6)),
        (SpawnError::JobUnknown(None), "job_unknown", None),
        (SpawnError::Os(4551), "os_error", Some(4551)),
        (SpawnError::Other, "other", None),
    ];
    for (error, kind, code) in cases {
        let event = properties(error);
        assert_eq!(event["reason"], "spawn_failed");
        assert_eq!(event["error_type"], kind, "{error:?}");
        assert_eq!(event["os_error_code"], serde_json::json!(code), "{error:?}");
        assert!(!event.contains_key("error_code"));
        assert!(!event.values().any(|value| value == "detail"));
    }
}
