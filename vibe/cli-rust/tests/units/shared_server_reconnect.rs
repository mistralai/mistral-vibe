//! Reconnecting after the shared app server died or got stuck: when, for how long, and which refusals end it.

use std::time::{Duration, Instant};

use vibe_rs::server::{Incoming, RequestFailure, RpcError, ServerHandle};
use vibe_rs::shared_server::heartbeat::STUCK_AFTER;
use vibe_rs::shared_server::reconnect::{
    classify, classify_connect, delay, health, target_of, wants, window, Failure, Health,
    Reconnect, MAX_DELAY, NOT_RESPONDING_AFTER, SPAWN_DEADLINE, STABLE_AFTER,
};
use vibe_rs::shared_server::{FallbackReason, Outcome, SpawnError};

fn rpc_failure(frame: &str) -> anyhow::Error {
    let incoming: Incoming = serde_json::from_str(frame).expect("frame parses");
    let rpc: RpcError = incoming.error.expect("frame carries an error");
    anyhow::Error::new(RequestFailure::Rpc(rpc)).context("session/resume failed")
}

#[test]
fn only_a_crash_of_the_shared_server_under_a_saved_session_reconnects() {
    assert!(wants(true, true, None, true));
    assert!(!wants(false, true, None, true), "a private server");
    assert!(!wants(true, false, None, true), "this CLI closed it");
    assert!(!wants(true, true, Some("stop"), true), "vibe stop");
    assert!(
        !wants(true, true, Some(""), true),
        "a stop without a reason"
    );
    assert!(!wants(true, true, None, false), "nothing saved to resume");
}

#[test]
fn only_a_loop_on_the_shared_server_has_a_target() {
    assert_eq!(target_of(None, None), None);
    assert_eq!(target_of(Some(&ServerHandle::Shared), None), None);
}

#[test]
fn delays_start_jittered_under_a_second_then_double_up_to_the_cap() {
    assert_eq!(delay(1, 0.0), Duration::ZERO);
    assert_eq!(delay(1, 1.0), Duration::from_secs(1));
    assert_eq!(delay(2, 1.0), Duration::from_secs(1));
    assert_eq!(delay(3, 1.0), Duration::from_secs(2));
    assert_eq!(delay(4, 0.0), Duration::from_secs(2));
    for attempt in 1..=64 {
        assert!(delay(attempt, 1.0) <= MAX_DELAY);
        assert!(delay(attempt, 7.0) <= MAX_DELAY, "jitter is clamped");
    }
}

#[test]
fn the_window_outlasts_the_replacement_of_a_stuck_server() {
    let window = window(STUCK_AFTER);
    assert!(window > STUCK_AFTER + SPAWN_DEADLINE, "{window:?}");
    assert!(window <= Duration::from_secs(300), "{window:?}");
}

#[test]
fn the_window_carries_over_a_loss_soon_after_a_reconnect_and_resets_once_stable() {
    let now = Instant::now();
    let span = Duration::from_secs(40);
    let mut budget = Reconnect::default();
    assert_eq!(budget.deadline(now, span), Some(now + span));
    budget.landed(now + Duration::from_secs(10));
    let soon = now + Duration::from_secs(20);
    assert_eq!(
        budget.deadline(soon, span),
        Some(now + span),
        "the same window"
    );
    let stable = now + Duration::from_secs(10) + STABLE_AFTER;
    assert_eq!(budget.deadline(stable, span), Some(stable + span));
    budget.exhausted();
    assert_eq!(budget.deadline(stable + span * 10, span), None);
}

#[test]
fn a_window_that_ran_out_stays_spent_even_after_a_stable_spell() {
    let now = Instant::now();
    let span = Duration::from_secs(40);
    let mut budget = Reconnect::default();
    assert_eq!(budget.deadline(now, span), Some(now + span));
    budget.landed(now + Duration::from_secs(10));
    assert_eq!(
        budget.deadline(now + span, span),
        None,
        "a crash loop stops"
    );
    let later = now + span + STABLE_AFTER * 3;
    assert_eq!(budget.deadline(later, span), None, "and stays stopped");
}

#[test]
fn only_refusals_no_new_server_changes_are_final() {
    let busy = r#"{"jsonrpc":"2.0","id":1,"error":{"code":"conflict","message":"Session is already open: abc","data":{"harnessCode":"session_busy"}}}"#;
    let held = r#"{"jsonrpc":"2.0","id":2,"error":{"code":"conflict","message":"Another connection holds session abc","data":{"reason":"held_by_another_connection","holder":{"clientPid":41234,"executable":"vibe-rs","terminal":"ttys003"}}}}"#;
    let missing =
        r#"{"jsonrpc":"2.0","id":3,"error":{"code":"not_found","message":"no such session"}}"#;
    let newer = r#"{"jsonrpc":"2.0","id":4,"error":{"code":"conflict","message":"newer","data":{"harnessCode":"store_requires_newer_reader"}}}"#;
    let internal = r#"{"jsonrpc":"2.0","id":5,"error":{"code":"internal_error","message":"engine not ready"}}"#;
    let overloaded = r#"{"jsonrpc":"2.0","id":6,"error":{"code":-32603,"message":"overloaded"}}"#;
    assert!(matches!(classify(&rpc_failure(held)), Failure::Fatal(_)));
    assert!(matches!(classify(&rpc_failure(missing)), Failure::Fatal(_)));
    assert!(matches!(classify(&rpc_failure(newer)), Failure::Fatal(_)));
    assert!(matches!(classify(&rpc_failure(busy)), Failure::Retry(_)));
    assert!(matches!(
        classify(&rpc_failure(internal)),
        Failure::Retry(_)
    ));
    assert!(matches!(
        classify(&rpc_failure(overloaded)),
        Failure::Retry(_)
    ));
    let closed = anyhow::Error::new(RequestFailure::AppServerClosed).context("session/resume");
    assert!(matches!(classify(&closed), Failure::Retry(_)));
    assert!(matches!(
        classify(&anyhow::anyhow!("writer task gone")),
        Failure::Retry(_)
    ));
}

#[test]
fn only_connect_refusals_that_hold_for_this_process_are_final() {
    let fatal = [
        FallbackReason::WrongOwner,
        FallbackReason::RunDirRejected("group-writable".into()),
    ];
    for reason in fatal {
        match classify_connect(&Outcome::Fallback(reason.clone())) {
            Failure::Fatal(text) => {
                assert!(!text.contains("Fallback("), "{text}");
                assert!(!text.contains("private app server"), "{text}");
            }
            other => panic!("{reason:?} should be final: {other:?}"),
        }
    }
    for code in ["not_vibe_cli", "started_by_a_session"] {
        let reason = FallbackReason::HelloRefused(code.into());
        match classify_connect(&Outcome::Fallback(reason.clone())) {
            Failure::Refused {
                code: got,
                reason: text,
            } => {
                assert_eq!(got, code);
                assert_eq!(text, reason.why());
            }
            other => panic!("{reason:?} is final only once it repeats: {other:?}"),
        }
    }
    let retried = [
        FallbackReason::NotResponding,
        FallbackReason::SpawnFailed("exec".into(), SpawnError::Other),
        FallbackReason::HelloRefused("overloaded".into()),
        FallbackReason::HelloRefused("bad_hello".into()),
        FallbackReason::HelloRefused("build_mismatch".into()),
        FallbackReason::ServerExited(Some(70)),
        FallbackReason::ServerExited(None),
    ];
    for reason in retried {
        match classify_connect(&Outcome::Fallback(reason.clone())) {
            Failure::Retry(text) => assert!(!text.contains("Fallback("), "{text}"),
            other => panic!("{reason:?} should retry: {other:?}"),
        }
    }
}

#[test]
fn a_stuck_server_is_one_silent_and_untouched_for_the_threshold() {
    let stuck = STUCK_AFTER;
    let long = stuck + Duration::from_secs(1);
    let short = Duration::from_secs(3);
    assert_eq!(health(long, None, Some(long), stuck), Health::Stuck);
    assert_eq!(health(long, Some(long), Some(long), stuck), Health::Stuck);
    assert_eq!(
        health(short, None, Some(long), stuck),
        Health::Answering,
        "it still sends"
    );
    assert_eq!(
        health(long, None, Some(short), stuck),
        Health::Answering,
        "it still touches"
    );
    assert_eq!(
        health(long, None, None, stuck),
        Health::Answering,
        "no endpoint to read"
    );
    let waited = NOT_RESPONDING_AFTER + Duration::from_secs(2);
    assert_eq!(
        health(waited, Some(waited), Some(short), stuck),
        Health::Silent(waited)
    );
    assert_eq!(
        health(short, Some(short), Some(short), stuck),
        Health::Answering
    );
}
