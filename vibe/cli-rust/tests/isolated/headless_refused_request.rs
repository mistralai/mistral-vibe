//! A request the app-server refuses while a headless run opens names its method once in the run's error.

use std::io::BufRead;
use std::sync::Arc;
use std::time::Duration;

use crate::common::self_exec::{headless_options, reply, reply_error, self_launch};
use serde_json::{json, Value};
use vibe_rs::headless::drive;
use vibe_rs::headless_run::StopRequests;
use vibe_rs::run_export::RunLimits;
use vibe_rs::server::Connect;

fn serve_refusing(refused: &str) {
    for line in std::io::stdin().lock().lines() {
        let msg: Value = serde_json::from_str(&line.unwrap()).unwrap();
        let Some(id) = msg.get("id") else {
            continue;
        };
        match msg["method"].as_str().unwrap_or_default() {
            method if method == refused => {
                reply_error(id, json!({"code": "not_implemented", "message": "refused"}))
            }
            "session/start" => reply(id, json!({"state": {"session": {"id": "session-1"}}})),
            "config/effective/read" => reply(id, json!({"config": {}})),
            _ => reply(id, json!({})),
        }
    }
}

#[test]
#[ignore]
fn fake_server_refuses_initialize() {
    serve_refusing("initialize");
}

#[test]
#[ignore]
fn fake_server_refuses_session_ready_wait() {
    serve_refusing("session/ready/wait");
}

#[test]
#[ignore]
fn fake_server_refuses_workspace_trust_status() {
    serve_refusing("workspace/trust/status");
}

#[test]
#[ignore]
fn fake_server_refuses_turn_start() {
    serve_refusing("turn/start");
}

#[tokio::test]
async fn a_refused_request_names_its_method_once() {
    for (helper, method) in [
        ("fake_server_refuses_initialize", "initialize"),
        (
            "fake_server_refuses_session_ready_wait",
            "session/ready/wait",
        ),
        (
            "fake_server_refuses_workspace_trust_status",
            "workspace/trust/status",
        ),
        ("fake_server_refuses_turn_start", "turn/start"),
    ] {
        let stop = Arc::new(StopRequests::new(RunLimits::default()));
        let report = tokio::time::timeout(
            Duration::from_secs(20),
            drive(
                &headless_options(),
                None,
                Connect::Spawn(self_launch(&test_name!(helper))),
                &stop,
            ),
        )
        .await
        .expect("headless run timed out");

        assert_eq!(
            report.result.error.expect("run error").message,
            format!("{method} failed: [not_implemented] refused"),
        );
    }
}
