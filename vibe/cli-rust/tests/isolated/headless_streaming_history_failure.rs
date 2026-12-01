//! A failed history read after a completed turn: streaming already
//! delivered its result as entries arrived and discards the history, so the
//! run still finishes; JSON cannot deliver its result, so the run fails as
//! an infrastructure failure.

use std::io::BufRead;
use std::sync::Arc;
use std::time::Duration;

use crate::common::entries::assistant;
use crate::common::self_exec::{headless_options, notify, reply, reply_error, self_launch};
use serde_json::{json, Value};
use vibe_rs::cli::{HeadlessOptions, OutputFormat};
use vibe_rs::headless_run::{iso_now, HeadlessRun, StopRequests};
use vibe_rs::run_export::{RunLimits, EXPORT_FILENAME};

#[test]
#[ignore]
fn fake_server_fails_history_read() {
    for line in std::io::stdin().lock().lines() {
        let msg: Value = serde_json::from_str(&line.unwrap()).unwrap();
        let Some(id) = msg.get("id") else {
            continue;
        };
        match msg["method"].as_str().unwrap_or_default() {
            // The failure under test: the turn completed, but the history
            // cannot be read back.
            "session/history/list" => reply_error(
                id,
                json!({"code": -32000, "message": "history unavailable"}),
            ),
            "session/start" => reply(id, json!({"state": {"session": {"id": "session-1"}}})),
            "config/effective/read" => reply(id, json!({"config": {}})),
            "turn/start" => {
                reply(id, json!({"turn": {"id": "turn-1"}}));
                // One completed assistant entry, then the turn ends.
                notify(
                    "history/entryAdded",
                    assistant("entry-1", "hi").completed().wrapped(),
                );
                notify(
                    "turn/completed",
                    json!({"turn": {"id": "turn-1", "status": "completed"}}),
                );
            }
            _ => reply(id, json!({})),
        }
    }
}

async fn run_against_failing_history(output: OutputFormat) -> (std::process::ExitCode, Value) {
    let output_dir = tempfile::tempdir().unwrap();
    let limits = RunLimits {
        max_turns: None,
        max_price: None,
        max_tokens: None,
        time_limit_s: None,
    };
    let headless = HeadlessRun::new(
        Some(output_dir.path().to_path_buf()),
        Arc::new(StopRequests::new(limits)),
        iso_now(),
    );
    let code = tokio::time::timeout(
        Duration::from_secs(30),
        vibe_rs::headless::run(
            HeadlessOptions {
                output,
                output_dir: Some(output_dir.path().to_path_buf()),
                ..headless_options()
            },
            None,
            self_launch(&test_name!("fake_server_fails_history_read")),
            headless,
        ),
    )
    .await
    .expect("headless run timed out");
    let export: Value = serde_json::from_str(
        &std::fs::read_to_string(output_dir.path().join(EXPORT_FILENAME)).expect("export written"),
    )
    .expect("export parses");
    (code, export)
}

#[tokio::test]
async fn streaming_run_finishes_when_history_read_fails() {
    let (code, export) = run_against_failing_history(OutputFormat::Streaming).await;
    assert_eq!(code, std::process::ExitCode::SUCCESS);
    assert_eq!(export["outcome"], "finished");
}

#[tokio::test]
async fn json_run_fails_when_history_read_fails() {
    let (code, export) = run_against_failing_history(OutputFormat::Json).await;
    assert_eq!(code, std::process::ExitCode::from(2));
    assert_eq!(export["outcome"], "infrastructure_failure");
}
