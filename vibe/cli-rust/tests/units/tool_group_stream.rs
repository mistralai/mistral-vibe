//! A running call shows none of its output until unfolded, then all of it so far, and stays unfolded once settled.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::session_nav::{self, Kind};
use vibe_rs::ui;

use crate::session_nav_support::{cursor, navigate};
use crate::support::{notify, press, redraw, render, rows};

fn call(id: &str, status: &str) -> Value {
    let generation = if status == "running" {
        "in_progress"
    } else {
        "completed"
    };
    json!({"id": id, "type": "effect", "turnId": "t1", "generationStatus": generation,
           "detail": {"kind": "shell", "display": {"verb": "Running", "message": format!("run {id}")}},
           "state": {"status": status, "outputText": ""}})
}

/// A turn whose settled `done` call and running `live` call fold into one group.
fn grouped() -> App {
    turn(&[call("done", "completed"), call("live", "running")])
}

/// A running turn holding `entries`.
fn turn(entries: &[Value]) -> App {
    let mut app = App::default();
    app.session.session_id = Some("session".into());
    app.set_status(Status::Ready);
    notify(
        &mut app,
        "turn/started",
        json!({"turn": {"id": "t1", "status": "running"}}),
    );
    for entry in entries {
        notify(&mut app, "history/entryAdded", json!({"entry": entry}));
    }
    app
}

fn patch(app: &mut App, ops: Value) {
    notify(
        app,
        "history/entryUpdated",
        json!({"entryId": "live", "patch": ops}),
    );
}

fn append(app: &mut App, text: &str) {
    patch(
        app,
        json!([{"op": "append", "path": "/state/outputText", "value": text}]),
    );
}

fn settle(app: &mut App) {
    patch(
        app,
        json!([
            {"op": "replace", "path": "/state", "value": {"status": "completed", "outputText": "a\nb\n"}},
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
        ]),
    );
}

fn screen(app: &mut App) -> Vec<String> {
    rows(&render(60, 20, |frame| ui::draw(app, frame)))
        .into_iter()
        .map(|row| row.trim_end().to_owned())
        .collect()
}

/// Whether any streamed `tick` line is on screen, asserting the running call's header `label` is.
fn shows_output(app: &mut App, label: &str) -> bool {
    let screen = screen(app);
    assert!(screen.iter().any(|row| row.contains(label)), "{screen:#?}");
    screen.iter().any(|row| row.contains("tick"))
}

/// The running `live` call after two appends, its group unfolded when `open`.
fn streamed(mut app: App, open: bool) -> App {
    if let Some(group) = app.view.transcript.group_of("live").filter(|_| open) {
        app.view.expanded.insert(group.key);
    }
    append(&mut app, "tick-1\n");
    append(&mut app, "tick-2\n");
    app
}

#[test]
fn a_folded_running_call_shows_none_of_its_output() {
    let mut folded_group = streamed(grouped(), false);
    assert!(!shows_output(&mut folded_group, "Running 1 command"));
    let mut open_group = streamed(grouped(), true);
    assert!(!shows_output(&mut open_group, "run live"));
    let mut lone = streamed(turn(&[call("live", "running")]), false);
    assert!(!shows_output(&mut lone, "run live"));
}

/// Ctrl+X, → unfolds the group, → enters it, ↓ reaches the running call, Space unfolds it.
fn unfold_running_call(app: &mut App) {
    navigate(app);
    assert_eq!(cursor(app).map(|c| c.1), Some(Kind::ToolGroup));
    for code in [KeyCode::Right, KeyCode::Right, KeyCode::Down] {
        press(app, code);
        redraw(app);
    }
    assert_eq!(cursor(app), Some(("live".into(), Kind::Tool)));
    assert!(session_nav::current(app).is_some_and(|item| item.folds && !item.open));
    press(app, KeyCode::Char(' '));
    redraw(app);
}

/// The rows from the running call's header down, trimmed of the group border.
fn call_rows(app: &mut App) -> Vec<String> {
    let screen = screen(app);
    let header = screen
        .iter()
        .position(|row| row.contains("run live"))
        .unwrap();
    screen[header + 1..]
        .iter()
        .take_while(|row| row.starts_with(['│', '└']))
        .map(|row| row.trim_start_matches(['│', '└', ' ']).to_owned())
        .collect()
}

#[test]
fn navigation_unfolds_a_running_call_into_all_its_output_so_far() {
    let mut app = grouped();
    append(&mut app, "tick-1\n");
    append(&mut app, "tick-2\n");
    unfold_running_call(&mut app);
    assert!(app.view.expanded.contains("live"));
    assert_eq!(call_rows(&mut app), ["tick-1", "tick-2"]);
    append(&mut app, "tick-3\n");
    assert_eq!(call_rows(&mut app), ["tick-1", "tick-2", "tick-3"]);
}

#[test]
fn an_unfolded_running_call_stays_unfolded_on_its_settled_result() {
    let mut app = grouped();
    append(&mut app, "tick-1\n");
    unfold_running_call(&mut app);
    settle(&mut app);
    assert_eq!(call_rows(&mut app), ["a", "b"]);
}

#[test]
fn a_running_call_without_output_does_not_fold() {
    let app = grouped();
    assert!(!app.view.transcript.is_expandable("live"));
}

#[test]
fn a_running_call_that_printed_only_control_sequences_does_not_fold() {
    let mut app = grouped();
    append(&mut app, "\x1b[2K\r");
    assert!(!app.view.transcript.is_expandable("live"));
}
