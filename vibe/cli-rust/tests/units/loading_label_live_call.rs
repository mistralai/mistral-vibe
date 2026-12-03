//! The loading line names the call still running once another call settles or a row lands.

use serde_json::{json, Value};
use vibe_rs::app::{App, Status};

use crate::support::notify;

fn call(id: &str, status_text: &str) -> Value {
    json!({"id": id, "type": "effect", "turnId": "t1", "generationStatus": "in_progress",
           "detail": {"kind": "shell", "display": {"statusText": status_text}},
           "state": {"status": "running"}})
}

fn running(calls: &[Value]) -> App {
    let mut app = App::default();
    app.set_status(Status::Ready);
    notify(
        &mut app,
        "turn/started",
        json!({"turn": {"id": "t1", "status": "running"}}),
    );
    for entry in calls {
        notify(&mut app, "history/entryAdded", json!({"entry": entry}));
    }
    app
}

fn settle(app: &mut App, id: &str) {
    let patch = json!([
        {"op": "replace", "path": "/state", "value": {"status": "completed"}},
        {"op": "replace", "path": "/generationStatus", "value": "completed"},
    ]);
    notify(
        app,
        "history/entryUpdated",
        json!({"entryId": id, "patch": patch}),
    );
}

#[test]
fn a_settled_call_hands_the_label_to_the_call_still_running() {
    let mut app = running(&[call("b", "Running command"), call("w", "Searching the web")]);
    assert_eq!(app.view.loading.label(), "Searching the web");

    settle(&mut app, "w");
    assert_eq!(app.view.loading.label(), "Running command");

    settle(&mut app, "b");
    assert_eq!(app.view.loading.label(), "Generating");
}

#[test]
fn a_steer_keeps_the_running_call_label() {
    let mut app = running(&[call("b", "Running command")]);
    let steer = json!({"id": "s1", "type": "message", "role": "user", "turnId": "t1",
                       "source": "turn_steer", "content": [{"type": "text", "text": "next"}]});
    notify(&mut app, "history/entryAdded", json!({"entry": steer}));
    assert_eq!(app.view.loading.label(), "Running command");
}
