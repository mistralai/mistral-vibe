//! Turn events that arrive before the `turn/start` reply, as on the Session
//! API path: the run keeps them and still answers with its own turn.

use std::io::BufRead;
use std::sync::Arc;
use std::time::Duration;

use crate::common::entries::assistant;
use crate::common::self_exec::{headless_options, notify, reply, self_launch};
use serde_json::{json, Value};
use vibe_rs::headless::drive;
use vibe_rs::headless_run::StopRequests;
use vibe_rs::run_export::{RunLimits, RunOutcome};
use vibe_rs::server::Connect;

fn turn(id: &str, status: &str) -> Value {
    json!({"id": id, "sessionId": "session-1", "status": status})
}

#[test]
#[ignore]
fn fake_server_streams_turn_before_reply() {
    for line in std::io::stdin().lock().lines() {
        let msg: Value = serde_json::from_str(&line.unwrap()).unwrap();
        let Some(id) = msg.get("id") else {
            continue;
        };
        let result = match msg["method"].as_str().unwrap_or_default() {
            "session/start" => json!({"state": {"session": {"id": "session-1"}}}),
            "config/effective/read" => json!({"config": {}}),
            // A turn queued after the run's own already answered: the run must not take it.
            "session/history/list" => json!({
                "items": [
                    assistant("entry-1", "early answer").turn("turn-1").completed().json(),
                    assistant("entry-2", "later answer").turn("turn-2").completed().json(),
                ],
                "nextCursor": null,
            }),
            "turn/start" => {
                // The whole turn, and the start of the next, run before the reply leaves.
                notify(
                    "turn/started",
                    json!({"turn": turn("turn-1", "in_progress")}),
                );
                notify(
                    "history/entryAdded",
                    assistant("entry-1", "early answer")
                        .turn("turn-1")
                        .completed()
                        .wrapped(),
                );
                notify(
                    "turn/completed",
                    json!({"turn": turn("turn-1", "completed")}),
                );
                notify(
                    "turn/started",
                    json!({"turn": turn("turn-2", "in_progress")}),
                );
                notify(
                    "history/entryAdded",
                    assistant("entry-2", "later answer")
                        .turn("turn-2")
                        .completed()
                        .wrapped(),
                );
                json!({"turn": turn("turn-1", "in_progress")})
            }
            _ => json!({}),
        };
        reply(id, result);
    }
}

#[tokio::test]
async fn a_turn_that_ends_before_its_reply_finishes_the_run_with_its_answer() {
    let launch = self_launch(&test_name!("fake_server_streams_turn_before_reply"));
    let stop = Arc::new(StopRequests::new(RunLimits::default()));
    let report = tokio::time::timeout(
        Duration::from_secs(20),
        drive(&headless_options(), None, Connect::Spawn(launch), &stop),
    )
    .await
    .expect("the run waited for a turn/completed it already received");

    assert_eq!(report.result.outcome, RunOutcome::Finished);
    assert!(report.result.stop_reason.is_none());
    assert_eq!(report.final_response.as_deref(), Some("early answer"));
}
