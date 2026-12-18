//! Every path that replaces the attached session drops the callbacks and the queue the left one owned.

use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::commands::clear;
use vibe_rs::server::PublicSessionState;
use vibe_rs::session_state::{self, Adopt};
use vibe_rs::sessions_page::actions;
use vibe_rs::{approval, question_app, rewind};

use crate::support::{message, queued, stub, with_status};

fn state(id: &str) -> PublicSessionState {
    serde_json::from_value(json!({"eventId": 1, "session": {"id": id}, "history": []})).unwrap()
}

fn callback(kind: &str, callback_id: &str) -> Value {
    json!({"callback": {
        "callbackId": callback_id,
        "sessionId": "left",
        "title": "User input required",
        "detail": {
            "kind": kind,
            "request": {"questions": [{"question": "Proceed?", "options": [{"label": "Yes"}]}]},
        },
    }})
}

/// Session `left`, with an open question, an open approval and an accepted queued prompt.
fn left_app() -> App {
    let mut app = with_status(Status::Ready);
    app.session.session_id = Some("left".into());
    assert!(question_app::on_callback_call(
        &mut app,
        &callback("user_input", "left-q")
    ));
    assert!(approval::on_callback_call(
        &mut app,
        &callback("approval", "left-a")
    ));
    app.queue.items.push(queued("queued-row", "queued"));
    app.view
        .transcript
        .add(&json!({"entry": message("queued-row", "user", "queued")}));
    app
}

/// One way another session replaces the attached one.
type Replace = fn(&mut App);

#[test]
fn every_replacing_path_drops_the_left_sessions_callbacks_and_queue() {
    let paths: [(&str, Replace); 4] = [
        ("clear", |app| {
            clear::apply_cleared(app, &stub(), &state("new"));
        }),
        ("rewind", |app| {
            let done = rewind::Event::Done {
                entry_id: "entry".into(),
                message: "again".into(),
                restore_errors: Vec::new(),
                old_session_id: "left".into(),
                inplace: false,
                state: Box::new(state("new")),
            };
            rewind::apply_event(app, &stub(), done);
        }),
        ("resume", |app| {
            app.sessions_page.busy = Some("new".into());
            let ticket = app.sessions_page.ticket;
            let opened = actions::Event::Opened(ticket, Ok(Box::new(state("new"))));
            actions::apply_event(app, &stub(), opened);
        }),
        ("snapshot handoff", |app| {
            session_state::adopt(app, &stub(), &state("new"), Adopt::Replace);
        }),
    ];
    let mut kept = Vec::new();
    for (name, replace) in paths {
        let mut app = left_app();
        replace(&mut app);
        assert!(app.is_session("new"), "{name}");
        let left = (
            app.question_app.open || !app.question_app.pending.is_empty(),
            app.approval.active.is_some() || app.approval.has_pending(),
            !app.queue.items.is_empty() || app.view.transcript.contains("queued-row"),
        );
        if left != (false, false, false) {
            kept.push(format!("{name}: (question, approval, queue) {left:?}"));
        }
    }
    assert!(kept.is_empty(), "{kept:#?}");
}

#[test]
fn a_replacing_state_restores_its_own_queue() {
    let mut app = left_app();
    let mut opened = state("new");
    opened.turn_queue = serde_json::from_value(json!({"paused": false, "items": [{
        "id": "q-new",
        "entries": [{"entryId": "new-row", "role": "user", "content": [{"type": "text", "text": "next"}]}],
    }]}))
    .unwrap();

    session_state::adopt(&mut app, &stub(), &opened, Adopt::Replace);

    let ids: Vec<_> = app
        .queue
        .items
        .iter()
        .map(|item| item.message_id.as_str())
        .collect();
    assert_eq!(ids, ["new-row"]);
    assert!(app.view.transcript.contains("new-row"));
}

#[test]
fn a_startup_adopt_keeps_the_callback_of_a_subagent_the_state_predates() {
    let mut app = with_status(Status::Ready);
    let mut call = callback("approval", "child-a");
    call["callback"]["sessionId"] = "child".into();
    assert!(approval::on_callback_call(&mut app, &call));

    session_state::adopt(&mut app, &stub(), &state("new"), Adopt::Replace);

    assert!(app.approval.active.is_some() || app.approval.has_pending());
}
