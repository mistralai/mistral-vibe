//! `/loop` analytics: `vibe.schedule.done` per manager change, and how the manager was opened.

use std::sync::Arc;
use std::time::Duration;

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::loops::{self, rpc};
use vibe_rs::rail;
use vibe_rs::server::{method, notification, Client, RequestFailure, RpcError};
use vibe_rs::telemetry::{self, event, TelemetryEvent};

use crate::support::{key, notify};

fn with_loops(loops: Value) -> (App, mpsc::Receiver<TelemetryEvent>) {
    let mut app = App::default();
    app.session.session_id = Some("session".into());
    app.set_status(Status::Ready);
    notify(
        &mut app,
        notification::SESSION_SNAPSHOT,
        json!({"sessionId": "session", "state": {
            "eventId": 1, "session": {"id": "session", "loops": loops}, "history": [],
        }}),
    );
    let (tx, rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);
    (app, rx)
}

fn watch() -> Value {
    json!({"id": "a", "prompt": "Build watch\nCheck it", "intervalSeconds": 600, "nextFireAt": 0.0})
}

/// The `slash_command_used` events recorded so far; Ctrl+X also records entering navigation mode.
fn opens(rx: &mut mpsc::Receiver<TelemetryEvent>) -> Vec<TelemetryEvent> {
    std::iter::from_fn(|| rx.try_recv().ok())
        .filter(|recorded| recorded.name == event::SLASH_COMMAND_USED)
        .collect()
}

fn properties(app: &App, method: &str, params: Value) -> Value {
    json!(rpc::properties(app, method, &params).expect("a tracked action"))
}

#[test]
fn a_new_loop_counts_as_a_changed_prompt_and_schedule() {
    let (app, _rx) = with_loops(json!([]));
    let params = json!({"sessionId": "session", "cron": "0 9 * * 1-5", "prompt": "Daily\nx"});
    assert_eq!(
        properties(&app, method::LOOPS_CREATE, params),
        json!({"source": "interface", "action": "create", "schedule_kind": "cron",
               "is_prompt_changed": true, "is_schedule_changed": true})
    );
}

#[test]
fn an_edit_compares_with_the_loop_it_saves_over() {
    let (app, _rx) = with_loops(json!([watch()]));
    let same_schedule = json!({"sessionId": "session", "loopId": "a", "interval": "10m",
                               "prompt": "Renamed\nCheck it"});
    assert_eq!(
        properties(&app, method::LOOPS_UPDATE, same_schedule),
        json!({"source": "interface", "action": "update", "schedule_kind": "interval",
               "is_prompt_changed": true, "is_schedule_changed": false})
    );
    let same_prompt = json!({"sessionId": "session", "loopId": "a", "interval": "1h",
                             "prompt": "Build watch\nCheck it"});
    let changed = properties(&app, method::LOOPS_UPDATE, same_prompt);
    assert_eq!(changed["is_prompt_changed"], false);
    assert_eq!(changed["is_schedule_changed"], true);
}

#[test]
fn a_typed_edit_compares_its_schedule_with_the_loop() {
    let (app, _rx) = with_loops(json!([watch()]));
    let same_schedule = json!({"sessionId": "session", "loopId": "a", "prompt": "Renamed\nCheck it",
                               "schedule": {"intervalSeconds": 600, "cron": null}});
    assert_eq!(
        properties(&app, method::LOOPS_UPDATE, same_schedule),
        json!({"source": "interface", "action": "update", "schedule_kind": "interval",
               "is_prompt_changed": true, "is_schedule_changed": false})
    );
    let to_cron = json!({"sessionId": "session", "loopId": "a", "prompt": "Build watch\nCheck it",
                         "schedule": {"intervalSeconds": null, "cron": "0 9 * * 1-5"}});
    let changed = properties(&app, method::LOOPS_UPDATE, to_cron);
    assert_eq!(changed["schedule_kind"], "cron");
    assert_eq!(changed["is_schedule_changed"], true);
}

#[test]
fn run_pause_resume_and_delete_carry_only_the_action() {
    let (app, _rx) = with_loops(json!([watch()]));
    let params = json!({"sessionId": "session", "loopId": "a"});
    for (method, action) in [
        (method::LOOPS_PAUSE, "pause"),
        (method::LOOPS_RESUME, "resume"),
    ] {
        assert_eq!(
            properties(&app, method, params.clone()),
            json!({"source": "interface", "action": action})
        );
    }
    assert_eq!(
        properties(&app, method::LOOPS_RUN, params.clone()),
        json!({"source": "interface", "action": "run"})
    );
    assert_eq!(
        properties(&app, method::LOOPS_DELETE, params),
        json!({"source": "interface", "action": "delete"})
    );
}

#[test]
fn an_untracked_method_records_nothing() {
    let (app, _rx) = with_loops(json!([watch()]));
    let params = json!({"sessionId": "session"});
    assert!(rpc::properties(&app, "loops/clear", &params).is_none());
}

#[test]
fn a_failure_is_typed_by_its_code_never_by_its_message() {
    let rpc_failure = |code: &str| {
        anyhow::Error::new(RequestFailure::Rpc(RpcError::synthetic(
            code,
            "No scheduled loop with id `secret prompt`.",
        )))
        .context("loops/run failed")
    };
    assert_eq!(
        rpc::error_type(&rpc_failure("invalid_params")),
        "invalid_params"
    );
    assert_eq!(
        rpc::error_type(&rpc_failure("internal_error")),
        "internal_error"
    );
    let closed = anyhow::Error::new(RequestFailure::AppServerClosed);
    assert_eq!(rpc::error_type(&closed), "app_server_closed");
    assert_eq!(rpc::error_type(&anyhow::anyhow!("timeout")), "unknown");
}

#[tokio::test]
async fn an_answer_that_does_not_parse_is_an_invalid_response() {
    let (client, _frames) = Client::stub_answering();
    let client = Arc::new(client);
    let (mut app, mut rx) = with_loops(json!([watch()]));
    let (events, _events_rx) = mpsc::channel(8);
    app.events = Some(events);
    loops::open(&mut app);
    loops::edit(&mut app);
    loops::handle_key(&mut app, &client, key(KeyCode::Enter));
    let recorded = tokio::time::timeout(Duration::from_secs(5), rx.recv())
        .await
        .expect("the outcome is recorded")
        .expect("an event");
    assert_eq!(recorded.properties["action"], "update");
    assert_eq!(recorded.properties["status"], "error");
    assert_eq!(recorded.properties["error_type"], "invalid_response");
}

#[tokio::test]
async fn delete_records_its_outcome_once_answered() {
    let (client, _frames) = Client::stub_answering();
    let client = Arc::new(client);
    let (mut app, mut rx) = with_loops(json!([watch()]));
    let (events, _events_rx) = mpsc::channel(8);
    app.events = Some(events);
    loops::open(&mut app);
    loops::handle_key(&mut app, &client, key(KeyCode::Char('d')));
    let recorded = tokio::time::timeout(Duration::from_secs(5), rx.recv())
        .await
        .expect("the outcome is recorded")
        .expect("an event");
    assert_eq!(recorded.name, event::SCHEDULE_DONE);
    assert_eq!(
        json!(recorded.properties),
        json!({"source": "interface", "action": "delete", "status": "success"})
    );
}

#[test]
fn the_rail_letter_opens_the_manager_and_records_the_keyboard_entry() {
    let (mut app, mut rx) = with_loops(json!([watch()]));
    let client = Arc::new(Client::stub());
    rail::enter(&mut app);
    assert!(rail::handle_key(
        &mut app,
        &client,
        &key(KeyCode::Char('o'))
    ));
    assert!(app.loops.open);
    let opened = opens(&mut rx);
    assert_eq!(opened.len(), 1);
    assert_eq!(opened[0].properties["command"], "loop");
    assert_eq!(opened[0].properties["entry_point"], "navigation");
}

#[test]
fn enter_on_the_loops_chip_in_navigation_mode_records_one_open() {
    let (mut app, mut rx) = with_loops(json!([watch()]));
    let client = Arc::new(Client::stub());
    rail::enter(&mut app);
    assert!(rail::handle_key(&mut app, &client, &key(KeyCode::Enter)));
    assert!(app.loops.open);
    let opened = opens(&mut rx);
    assert_eq!(opened.len(), 1);
    assert_eq!(opened[0].properties["command"], "loop");
    assert_eq!(opened[0].properties["entry_point"], "navigation");
}

#[test]
fn reselecting_the_open_manager_from_the_rail_records_nothing() {
    let (mut app, mut rx) = with_loops(json!([watch()]));
    let client = Arc::new(Client::stub());
    loops::open(&mut app);
    rail::enter(&mut app);
    assert!(rail::handle_key(
        &mut app,
        &client,
        &key(KeyCode::Char('o'))
    ));
    assert!(app.loops.open);
    assert!(opens(&mut rx).is_empty(), "the manager was already open");
}

#[test]
fn switching_onto_the_manager_records_it_once_and_leaving_records_nothing() {
    let (mut app, mut rx) = with_loops(json!([watch()]));
    app.goal.goal = Some(
        serde_json::from_value(json!({
            "goalId": "goal-1", "revision": 1, "objectiveRevision": 1,
            "objective": "Ship it", "status": "active", "tokenBudget": 50000,
            "tokensUsed": 0, "timeUsedSeconds": 0,
        }))
        .unwrap(),
    );
    let client = Arc::new(Client::stub());
    rail::open(&mut app, &client, rail::Item::Goal);
    rail::switch(&mut app, &client, false);
    assert!(app.loops.open);
    let opened = opens(&mut rx);
    assert_eq!(opened.len(), 1);
    assert_eq!(opened[0].properties["command"], "loop");
    assert_eq!(opened[0].properties["entry_point"], "navigation");
    rail::switch(&mut app, &client, true);
    assert!(!app.loops.open);
    assert!(
        opens(&mut rx).is_empty(),
        "leaving the manager records nothing"
    );
}

#[test]
fn loop_with_arguments_is_told_from_the_bare_command() {
    let (app, mut rx) = with_loops(json!([]));
    telemetry::slash_command_with_args(&app, "/loop");
    let recorded = rx.try_recv().expect("an event");
    assert_eq!(recorded.name, event::SLASH_COMMAND_USED);
    assert_eq!(
        json!(recorded.properties),
        json!({"command": "loop", "command_type": "builtin", "has_args": true})
    );
}
