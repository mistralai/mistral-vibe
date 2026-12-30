//! A subagent that stops before its questions are answered closes them.

use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::question_app::{self, QuestionSource};
use vibe_rs::server::{PublicChildSession, RequestFailure, RpcError};
use vibe_rs::terminal_notifier::TerminalNotifier;

use crate::feedback_support::warnings;
use crate::support::with_status;

fn app() -> App {
    let mut app = with_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    app.session.session_id = Some("root".into());
    app
}

fn ask(app: &mut App, callback_id: &str, session_id: &str) {
    let params = json!({"callback": {
        "callbackId": callback_id,
        "title": "Asking question",
        "sessionId": session_id,
        "detail": {
            "kind": "user_input",
            "request": {"questions": [{"question": "Proceed?", "options": [{"label": "Yes"}]}]},
        },
    }});
    assert!(question_app::on_callback_call(app, &params));
}

fn child(status: &str) -> PublicChildSession {
    let mut status_union = json!({"type": status});
    if status == "blocked" {
        status_union["callbackId"] = Value::from("q1");
    }
    serde_json::from_value(json!({
        "id": "child",
        "name": "explore-1",
        "agentType": "explore",
        "status": status_union,
        "createdAt": 0,
        "updatedAt": 0,
    }))
    .unwrap()
}

fn open_session(app: &App) -> Option<&str> {
    match app.question_app.source.as_ref()? {
        QuestionSource::Callback(address) => address.session_id.as_deref(),
    }
}

#[test]
fn a_stopped_subagent_closes_its_open_and_queued_questions_only() {
    for stopped in ["idle", "failed", "archived"] {
        let mut app = app();
        ask(&mut app, "q1", "child");
        ask(&mut app, "q2", "other");
        ask(&mut app, "q3", "child");

        for status in ["running", "blocked"] {
            question_app::on_child_updated(&mut app, &child(status), None);
            assert_eq!(open_session(&app), Some("child"));
            assert_eq!(app.question_app.pending.len(), 2);
        }

        question_app::on_child_updated(&mut app, &child(stopped), None);

        assert!(app.question_app.open, "{stopped}");
        assert_eq!(open_session(&app), Some("other"), "{stopped}");
        assert!(app.question_app.pending.is_empty(), "{stopped}");
        assert_eq!(warnings(&app).len(), 1, "{stopped}");
    }
}

#[test]
fn closing_a_queued_question_resumes_the_loading_line() {
    let mut app = app();
    app.chat_input.last_keystroke = Some(vibe_rs::clock::now());
    ask(&mut app, "q1", "child");
    assert!(!app.question_app.open);
    assert_eq!(app.view.loading.label(), "Asking question");

    question_app::on_child_updated(&mut app, &child("idle"), None);

    assert!(app.question_app.pending.is_empty());
    assert_ne!(app.view.loading.label(), "Asking question");
}

#[test]
fn closing_a_subagent_open_and_queued_questions_rings_no_bell() {
    let mut app = app();
    app.terminal_notifier = TerminalNotifier::default();
    app.terminal_notifier.configure(true, true);
    ask(&mut app, "q1", "child");
    ask(&mut app, "q2", "child");
    app.terminal_notifier.take_bell();
    app.terminal_notifier.set_focus(false);

    question_app::on_child_updated(&mut app, &child("idle"), None);

    assert!(!app.question_app.open);
    assert!(!app.terminal_notifier.take_bell());
}

#[test]
fn only_a_closed_or_unknown_callback_counts_as_gone() {
    let failure = |code: &str| {
        RequestFailure::Rpc(RpcError {
            code: Value::from(code),
            message: String::new(),
            data: None,
        })
    };
    assert!(failure("callback_closed").is_callback_gone());
    assert!(failure("not_found").is_callback_gone());
    assert!(!failure("invalid_params").is_callback_gone());
    assert!(!RequestFailure::AppServerClosed.is_callback_gone());
}

#[test]
fn a_stopped_subagent_without_questions_adds_no_notice() {
    let mut app = app();
    ask(&mut app, "q1", "other");

    question_app::on_child_updated(&mut app, &child("idle"), None);

    assert_eq!(open_session(&app), Some("other"));
    assert!(warnings(&app).is_empty());
}
