//! A session switch drops the questions and approvals of the session it departs from.

use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::server::{
    notification, server_method, CallbackAddress, Notification, PublicChildSession,
    PublicSessionState,
};
use vibe_rs::sessions_page::adopt::drop_departed_callbacks;
use vibe_rs::{approval, event_handler, question_app};

use crate::support::wired::Wired;
use crate::support::with_status;

const TITLE: &str = "User input required";

fn callback(kind: &str, callback_id: &str, session_id: Value) -> Value {
    json!({"callback": {
        "callbackId": callback_id,
        "sessionId": session_id,
        "title": TITLE,
        "detail": {
            "kind": kind,
            "request": {"questions": [{"question": "Proceed?", "options": [{"label": "Yes"}]}]},
        },
    }})
}

fn ask(app: &mut App, callback_id: &str, session_id: &str) {
    assert!(question_app::on_callback_call(
        app,
        &callback("user_input", callback_id, json!(session_id))
    ));
}

fn approve(app: &mut App, callback_id: &str, session_id: &str) {
    assert!(approval::on_callback_call(
        app,
        &callback("approval", callback_id, json!(session_id))
    ));
}

fn session(id: &str) -> PublicSessionState {
    serde_json::from_value(json!({"eventId": 1, "session": {"id": id}})).unwrap()
}

/// Session `opened`, with one subagent session `opened-child`.
fn opened() -> PublicSessionState {
    let mut state = session("opened");
    state.child_sessions = vec![child("opened-child")];
    state
}

fn child(id: &str) -> PublicChildSession {
    PublicChildSession {
        id: id.into(),
        ..Default::default()
    }
}

fn left_app() -> App {
    let mut app = with_status(Status::Ready);
    app.session.session_id = Some("left".into());
    app
}

fn departed(app: &App) -> Vec<&str> {
    let sessions = app.session.departed_sessions.iter();
    sessions.map(|(id, _)| id.as_str()).collect()
}

fn open_question(app: &App) -> Option<&str> {
    let source = app
        .question_app
        .source
        .as_ref()
        .filter(|_| app.question_app.open)?;
    let question_app::QuestionSource::Callback(address) = source;
    Some(address.callback_id.as_str())
}

#[test]
fn a_switch_drops_the_departed_sessions_callbacks_and_keeps_the_opened_ones() {
    let mut app = left_app();
    ask(&mut app, "left-q", "left");
    ask(&mut app, "child-q", "opened-child");
    approve(&mut app, "left-a", "left");
    approve(&mut app, "opened-a", "opened");

    drop_departed_callbacks(&mut app, &opened());

    assert_eq!(open_question(&app), Some("child-q"));
    assert!(app.question_app.pending.is_empty());
    let active = app
        .approval
        .active
        .as_ref()
        .map(|cb| cb.address.callback_id.as_str());
    assert_eq!(active, Some("opened-a"));
    assert!(!app.approval.has_pending());
}

#[test]
fn a_switch_leaves_no_waiting_label_when_only_the_departed_session_waited() {
    let mut app = left_app();
    ask(&mut app, "left-q", "left");
    approve(&mut app, "left-a", "left");
    assert!(app.view.loading.action_required().is_some());

    drop_departed_callbacks(&mut app, &opened());

    assert!(!app.callback_waiting());
    assert_eq!(app.view.loading.action_required(), None);
}

#[test]
fn a_dropped_callback_opens_again_when_its_session_delivers_it_again() {
    let mut app = left_app();
    ask(&mut app, "left-q", "left");
    approve(&mut app, "left-a", "left");
    drop_departed_callbacks(&mut app, &opened());

    ask(&mut app, "left-q", "left");
    approve(&mut app, "left-a", "left");

    assert_eq!(open_question(&app), Some("left-q"));
    let active = app
        .approval
        .active
        .as_ref()
        .map(|cb| cb.address.callback_id.as_str());
    assert_eq!(active, Some("left-a"));
}

#[tokio::test]
async fn a_callback_the_departed_session_sends_after_the_switch_is_dropped() {
    let mut wired = Wired::ready();
    wired.app.session.session_id = Some("left".into());
    wired.app.subagents.sessions = vec![child("left-child")];
    drop_departed_callbacks(&mut wired.app, &opened());
    wired.app.set_session_id("opened".into());

    for (callback_id, session_id) in [("q1", "left"), ("q2", "left-child"), ("q3", "opened-child")]
    {
        let event = Notification {
            method: server_method::CALLBACK_CALL.into(),
            params: callback("user_input", callback_id, json!(session_id)),
        };
        assert!(event_handler::apply_notification(
            &mut wired.app,
            &wired.client,
            &event
        ));
    }

    assert_eq!(open_question(&wired.app), Some("q3"));
    assert!(wired.app.question_app.pending.is_empty());
}

#[test]
fn departed_sessions_add_up_until_one_is_opened_again() {
    let mut app = with_status(Status::Ready);
    app.session.session_id = Some("left".into());
    drop_departed_callbacks(&mut app, &opened());
    app.session.session_id = Some("opened".into());
    app.subagents.sessions = vec![child("opened-child")];

    drop_departed_callbacks(&mut app, &session("third"));
    assert_eq!(departed(&app), ["left", "opened", "opened-child"]);

    app.session.session_id = Some("third".into());
    app.subagents.sessions.clear();
    drop_departed_callbacks(&mut app, &session("left"));
    assert_eq!(departed(&app), ["opened", "opened-child", "third"]);
}

#[test]
fn a_rejected_answer_of_the_departed_session_is_not_reopened() {
    let mut app = left_app();
    drop_departed_callbacks(&mut app, &opened());
    let address = CallbackAddress {
        callback_id: "q1".into(),
        session_id: Some("left".into()),
    };
    let request = serde_json::from_value(
        callback("user_input", "q1", json!("left"))["callback"]["detail"]["request"].clone(),
    )
    .unwrap();

    // The answer was in flight when the switch departed its session.
    let sent = vibe_rs::app::AnswerInFlight {
        answer: 1,
        address: address.clone(),
        first_asked: vibe_rs::app::Asked::default(),
    };
    let key = ("left".to_owned(), "q1".to_owned());
    app.question_app.answering.insert(key.clone(), sent);
    question_app::apply_event(
        &mut app,
        question_app::Event {
            reply: Err("backend gone".into()),
            retry: Some((address, request)),
            answered: Some((key, 1)),
        },
    );

    assert!(!app.question_app.open);
    assert!(app.question_app.pending.is_empty());
}

#[test]
fn a_switch_shows_the_label_of_a_callback_still_waiting() {
    let mut app = left_app();
    ask(&mut app, "child-q", "opened-child");
    approve(&mut app, "left-a", "left");
    assert_eq!(
        app.view.loading.action_required(),
        Some("Waiting for approval")
    );

    drop_departed_callbacks(&mut app, &opened());

    assert_eq!(app.view.loading.action_required(), Some(TITLE));
}

#[tokio::test]
async fn a_subagent_the_departed_session_announces_late_is_departed_too() {
    let mut wired = Wired::ready();
    wired.app.session.session_id = Some("left".into());
    drop_departed_callbacks(&mut wired.app, &opened());
    wired.app.set_session_id("opened".into());

    let announced = Notification {
        method: notification::CHILD_SESSION_UPDATED.into(),
        params: json!({"sessionId": "left", "childSession": {"id": "late-child"}}),
    };
    assert!(event_handler::apply_notification(
        &mut wired.app,
        &wired.client,
        &announced
    ));
    let asked = Notification {
        method: server_method::CALLBACK_CALL.into(),
        params: callback("user_input", "q1", json!("late-child")),
    };
    assert!(event_handler::apply_notification(
        &mut wired.app,
        &wired.client,
        &asked
    ));

    assert_eq!(open_question(&wired.app), None);
    assert!(wired.app.question_app.pending.is_empty());
}

#[tokio::test]
async fn resuming_a_session_takes_back_a_subagent_its_state_predates() {
    let mut wired = Wired::ready();
    wired.app.session.session_id = Some("left".into());
    drop_departed_callbacks(&mut wired.app, &opened());
    wired.app.set_session_id("opened".into());
    let announced = Notification {
        method: notification::CHILD_SESSION_UPDATED.into(),
        params: json!({"sessionId": "left", "childSession": {"id": "late-child"}}),
    };
    event_handler::apply_notification(&mut wired.app, &wired.client, &announced);

    drop_departed_callbacks(&mut wired.app, &session("left"));
    wired.app.set_session_id("left".into());
    let asked = Notification {
        method: server_method::CALLBACK_CALL.into(),
        params: callback("user_input", "q1", json!("late-child")),
    };
    event_handler::apply_notification(&mut wired.app, &wired.client, &asked);

    assert_eq!(departed(&wired.app), ["opened"]);
    assert_eq!(open_question(&wired.app), Some("q1"));
}

#[test]
fn a_rewind_dropping_a_subagent_drops_its_callbacks() {
    let mut app = with_status(Status::Ready);
    app.session.session_id = Some("opened".into());
    app.subagents.sessions = vec![child("opened-child")];
    ask(&mut app, "q1", "opened-child");

    drop_departed_callbacks(&mut app, &session("opened"));

    assert_eq!(departed(&app), ["opened-child"]);
    assert_eq!(open_question(&app), None);
}
