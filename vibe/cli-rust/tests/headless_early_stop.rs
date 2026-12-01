//! A run stopped before its session opens ends at once, without the stop grace.
#![allow(clippy::disallowed_methods)] // Tests drive tasks directly; replay acks never run here.

use std::io::BufRead;
use std::sync::Arc;
use std::time::{Duration, Instant};

use common::self_exec::{headless_options, self_launch};
use vibe_rs::headless::drive;
use vibe_rs::headless_run::StopRequests;
use vibe_rs::run_export::{RunLimits, RunOutcome};
use vibe_rs::server::Connect;

#[path = "common/mod.rs"]
mod common;

#[test]
#[ignore]
fn fake_server_never_answers() {
    for line in std::io::stdin().lock().lines() {
        if line.is_err() {
            break;
        }
    }
}

#[tokio::test]
async fn a_stop_before_initialize_is_answered_ends_the_run_within_a_second() {
    let stop = Arc::new(StopRequests::new(RunLimits::default()));
    let stopping = stop.clone();
    tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(200)).await;
        stopping.request(RunOutcome::Terminated);
    });
    let started = Instant::now();
    let report = drive(
        &headless_options(),
        None,
        Connect::Spawn(self_launch("fake_server_never_answers")),
        &stop,
    )
    .await;

    assert!(
        started.elapsed() < Duration::from_secs(1),
        "{:?}",
        started.elapsed()
    );
    assert_eq!(report.result.outcome, RunOutcome::Terminated);
    assert!(report.result.stop_reason.is_none());
    assert!(report.result.session_id.is_none());
}
