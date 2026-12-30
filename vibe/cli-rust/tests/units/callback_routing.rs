//! Every callback kind is answered at the session that raised it, root or subagent.

use std::sync::atomic::AtomicU64;
use std::sync::{Arc, Mutex};

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::question_app::MAX_PENDING_QUESTIONS;
use vibe_rs::server::{
    callback, method, server_method, ActiveSession, CallbackAddress, CallbackOutput, Client,
    Notification, Pending, PublicSessionState, CALLBACK_KINDS,
};
use vibe_rs::ui_event;
use vibe_rs::{approval, event_handler, question_app};

use crate::feedback_support::errors;
use crate::support::wired::{generating, Wired};
use crate::support::{key, stub, with_status};

const ROOT: &str = "session-root";
const TITLE: &str = "User input required";

/// `wired` generating a turn in the root session.
fn at_root(mut wired: Wired) -> Wired {
    wired.app.session.status = generating();
    wired.app.session.session_id = Some(ROOT.into());
    wired
}

fn root_app() -> App {
    let mut app = with_status(generating());
    app.session.session_id = Some(ROOT.into());
    app
}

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

fn ask(app: &mut App, callback_id: &str, session_id: Value) -> bool {
    question_app::on_callback_call(app, &callback("user_input", callback_id, session_id))
}

fn answer_question(app: &mut App, client: &Arc<Client>) {
    assert!(app.question_app.open);
    app.question_app.mount_time = None;
    question_app::select(app, client);
}

async fn result_target(wired: &mut Wired) -> (String, String) {
    let frame = wired.next_frame().await;
    assert_eq!(frame["method"], method::CALLBACK_RESULT);
    let params = &frame["params"];
    (
        params["sessionId"].as_str().unwrap().to_owned(),
        params["result"]["callbackId"].as_str().unwrap().to_owned(),
    )
}

#[tokio::test]
async fn a_subagent_question_is_answered_at_the_subagent_session() {
    let mut wired = at_root(Wired::ready());
    ask(&mut wired.app, "q1", json!("child"));

    answer_question(&mut wired.app, &wired.client);

    assert_eq!(
        result_target(&mut wired).await,
        ("child".into(), "q1".into())
    );
}

#[tokio::test]
async fn a_question_without_a_session_falls_back_to_the_root() {
    for session_id in [Value::Null, json!("")] {
        let mut wired = at_root(Wired::ready());
        ask(&mut wired.app, "q1", session_id);

        answer_question(&mut wired.app, &wired.client);

        assert_eq!(result_target(&mut wired).await, (ROOT.into(), "q1".into()));
    }
}

#[tokio::test]
async fn a_subagent_approval_is_answered_at_the_subagent_session() {
    let mut wired = at_root(Wired::ready());
    wired.app.set_status(Status::Ready);
    assert!(approval::on_callback_call(
        &mut wired.app,
        &callback("approval", "a1", json!("child"))
    ));
    wired.app.approval.mount_time = None;

    approval::handle_key(&mut wired.app, &wired.client, key(KeyCode::Enter));

    assert_eq!(
        result_target(&mut wired).await,
        ("child".into(), "a1".into())
    );
}

#[tokio::test]
async fn concurrent_questions_queue_and_each_answer_reaches_its_session() {
    let mut wired = at_root(Wired::ready());
    ask(&mut wired.app, "q1", json!("child-a"));
    ask(&mut wired.app, "q2", json!("child-b"));
    ask(&mut wired.app, "q1", json!("child-a"));
    assert_eq!(wired.app.question_app.pending.len(), 1);

    answer_question(&mut wired.app, &wired.client);
    assert_eq!(
        result_target(&mut wired).await,
        ("child-a".into(), "q1".into())
    );
    let accepted = wired.events.recv().await.expect("first reply");
    ui_event::apply(&mut wired.app, &wired.client, accepted);
    assert_eq!(wired.app.view.loading.label(), TITLE);

    answer_question(&mut wired.app, &wired.client);
    assert_eq!(
        result_target(&mut wired).await,
        ("child-b".into(), "q2".into())
    );
    assert!(!wired.app.question_app.open);
    assert_eq!(wired.app.view.loading.label(), TITLE);
    let accepted = wired.events.recv().await.expect("second reply");
    ui_event::apply(&mut wired.app, &wired.client, accepted);
    assert_ne!(wired.app.view.loading.label(), TITLE);
}

#[test]
fn the_question_backlog_is_bounded_and_defers_delivery() {
    let mut app = root_app();
    for index in 0..=MAX_PENDING_QUESTIONS {
        assert!(ask(&mut app, &format!("q{index}"), json!("child")));
    }
    assert_eq!(app.question_app.pending.len(), MAX_PENDING_QUESTIONS);
    assert!(!ask(&mut app, "overflow", json!("child")));
    assert!(ask(&mut app, "q0", json!("child")));
}

#[test]
fn a_question_delivered_during_startup_opens_once_the_session_is_ready() {
    let mut app = with_status(Status::Starting);
    let call = Notification {
        method: server_method::CALLBACK_CALL.into(),
        params: callback("user_input", "q1", json!(ROOT)),
    };

    assert!(event_handler::apply_notification(&mut app, &stub(), &call));
    question_app::show_pending(&mut app);
    assert!(!app.question_app.open);
    assert!(!question_app::waiting(&app));

    app.session.status = Status::Ready;
    question_app::show_pending(&mut app);
    assert!(app.question_app.open);
    assert!(app.question_app.pending.is_empty());
}

#[test]
fn a_child_question_whose_child_stopped_during_startup_does_not_open_once_the_session_is_ready() {
    let mut app = with_status(Status::Starting);
    app.session.session_id = Some(ROOT.into());
    let child = |status: &str| {
        json!({
            "id": "child", "name": "explore-1", "agentType": "explore",
            "status": {"type": status}, "createdAt": 0, "updatedAt": 0,
        })
    };
    for (method, params) in [
        (
            "session/childSessionUpdated",
            json!({"sessionId": ROOT, "eventId": 2, "childSession": child("running")}),
        ),
        (
            server_method::CALLBACK_CALL,
            callback("user_input", "cq", json!("child")),
        ),
        (
            "session/childSessionUpdated",
            json!({"sessionId": ROOT, "eventId": 3, "childSession": child("idle")}),
        ),
    ] {
        let event = Notification {
            method: method.into(),
            params,
        };
        assert!(event_handler::apply_notification(&mut app, &stub(), &event));
    }

    // The handshake state covers the stop.
    app.session.status = Status::Ready;
    let state: PublicSessionState = serde_json::from_value(json!({
        "eventId": 3,
        "session": {"id": ROOT},
    }))
    .unwrap();
    vibe_rs::resync::started(&mut app, &stub(), &state, Vec::new());
    question_app::show_pending(&mut app);
    assert!(!app.question_app.open);
    assert!(app.question_app.pending.is_empty());
}

#[tokio::test(flavor = "current_thread")]
async fn child_updates_received_before_a_startup_question_leave_it_open_once_ready() {
    let child = |status: &str| {
        json!({
            "id": "child", "name": "explore-1", "agentType": "explore",
            "status": {"type": status}, "createdAt": 0, "updatedAt": 0,
        })
    };
    // Attached before or after the events came; the startup state covers them or predates them.
    // Attached first is a control: the question then knows its root position.
    for (attached_first, state_event_id) in [(true, 3), (false, 3), (false, 1)] {
        let mut app = with_status(Status::Starting);
        let client = stub();
        let (startup_tx, _startup_rx) = mpsc::channel(16);
        let attach = |app: &mut App| {
            event_handler::apply_startup_event(
                app,
                &client,
                &startup_tx,
                vibe_rs::startup::StartupEvent::Attached(ROOT.into()),
            );
        };
        if attached_first {
            attach(&mut app);
        }
        for (method, params) in [
            (
                "session/childSessionUpdated",
                json!({"sessionId": ROOT, "eventId": 2, "childSession": child("idle")}),
            ),
            (
                "session/childSessionUpdated",
                json!({"sessionId": ROOT, "eventId": 3, "childSession": child("running")}),
            ),
            (
                server_method::CALLBACK_CALL,
                callback("user_input", "cq", json!("child")),
            ),
        ] {
            let event = Notification {
                method: method.into(),
                params,
            };
            assert!(event_handler::apply_notification(&mut app, &client, &event));
        }
        if !attached_first {
            attach(&mut app);
        }

        let state: PublicSessionState = serde_json::from_value(json!({
            "eventId": state_event_id,
            "session": {"id": ROOT},
            "childSessions": [child("running")],
        }))
        .unwrap();
        vibe_rs::session_state::adopt(
            &mut app,
            &client,
            &state,
            vibe_rs::session_state::Adopt::Replace,
        );
        app.session.status = Status::Ready;
        vibe_rs::resync::started(&mut app, &client, &state, Vec::new());
        question_app::show_pending(&mut app);
        assert!(
            app.question_app.open,
            "attached first: {attached_first}, state at {state_event_id}"
        );
    }
}

#[tokio::test(flavor = "current_thread")]
async fn child_updates_the_worktree_wait_stored_order_against_its_question_once_ready() {
    let child = |status: &str| {
        json!({
            "id": "child", "name": "explore-1", "agentType": "explore",
            "status": {"type": status}, "createdAt": 0, "updatedAt": 0,
        })
    };
    let updated = |event_id: u64, status: &str| Notification {
        method: "session/childSessionUpdated".into(),
        params: json!({"sessionId": ROOT, "eventId": event_id, "childSession": child(status)}),
    };
    let asked = Notification {
        method: server_method::CALLBACK_CALL.into(),
        params: callback("user_input", "cq", json!("child")),
    };
    // Stored unapplied during the settle wait: the stop after the question closes it, the one
    // before it leaves it open.
    for (absorbed, stopped, open) in [
        (
            vec![updated(3, "running"), asked.clone(), updated(4, "idle")],
            "idle",
            false,
        ),
        (
            vec![updated(3, "idle"), updated(4, "running"), asked.clone()],
            "running",
            true,
        ),
    ] {
        let mut app = with_status(Status::Starting);
        let client = stub();
        let (startup_tx, _startup_rx) = mpsc::channel(16);
        event_handler::apply_startup_event(
            &mut app,
            &client,
            &startup_tx,
            vibe_rs::startup::StartupEvent::Attached(ROOT.into()),
        );
        let state: PublicSessionState = serde_json::from_value(json!({
            "eventId": 5,
            "session": {"id": ROOT},
            "childSessions": [child(stopped)],
        }))
        .unwrap();
        vibe_rs::session_state::adopt(
            &mut app,
            &client,
            &state,
            vibe_rs::session_state::Adopt::Replace,
        );
        app.session.status = Status::Ready;
        vibe_rs::resync::started(&mut app, &client, &state, absorbed);
        question_app::show_pending(&mut app);
        assert_eq!(app.question_app.open, open, "child {stopped}");
        assert!(app.question_app.pending.is_empty());
    }
}

#[test]
fn a_question_settled_during_startup_does_not_open_once_the_session_is_ready() {
    for state_event_id in [2, 4] {
        let mut app = with_status(Status::Starting);
        app.session.session_id = Some(ROOT.into());
        let mut entry = callback("user_input", "q1", json!(ROOT))["callback"].clone();
        entry["id"] = json!("q1");
        entry["type"] = json!("callback");
        let added = json!({"sessionId": ROOT, "eventId": 2, "entry": entry});
        let answered = json!({"status": "answered", "output": {"type": "user_input", "result": {"answers": [], "cancelled": false}}});
        let settled = json!({
            "sessionId": ROOT, "eventId": 3, "entryId": "q1",
            "patch": [{"op": "replace", "path": "/state", "value": answered}],
        });
        for (method, params) in [
            ("history/entryAdded", added),
            (
                server_method::CALLBACK_CALL,
                callback("user_input", "q1", json!(ROOT)),
            ),
            ("history/entryUpdated", settled),
        ] {
            let event = Notification {
                method: method.into(),
                params,
            };
            assert!(event_handler::apply_notification(&mut app, &stub(), &event));
        }

        // The handshake state either predates the settlement or covers it.
        app.session.status = Status::Ready;
        let state: PublicSessionState = serde_json::from_value(json!({
            "eventId": state_event_id,
            "session": {"id": ROOT},
        }))
        .unwrap();
        vibe_rs::resync::started(&mut app, &stub(), &state, Vec::new());
        question_app::show_pending(&mut app);
        assert!(!app.question_app.open, "state at {state_event_id}");
        assert!(app.question_app.pending.is_empty());
    }
}

#[test]
fn adopting_a_running_turn_keeps_only_a_delivered_callback_waiting_on_the_user() {
    let running: PublicSessionState = serde_json::from_value(json!({
        "eventId": 1,
        "session": {"id": ROOT, "status": {"type": "running", "activeTurnId": "turn-1"}},
    }))
    .unwrap();
    let mut app = with_status(Status::Starting);
    ask(&mut app, "q1", json!(ROOT));
    event_handler::adopt_active_turn(&mut app, &running);
    assert_eq!(app.view.loading.action_required(), Some(TITLE));

    let mut app = root_app();
    app.view.loading.begin_action_required(TITLE);
    event_handler::adopt_active_turn(&mut app, &running);
    assert_eq!(app.view.loading.action_required(), None);
}

#[test]
fn a_question_delivered_while_typing_during_startup_waits_for_the_pause_once_ready() {
    let mut app = with_status(Status::Starting);
    app.chat_input.last_keystroke = Some(vibe_rs::clock::now());
    ask(&mut app, "q1", json!(ROOT));
    assert!(question_app::typing_pause_deadline(&app).is_none());

    app.session.status = Status::Ready;
    question_app::show_pending(&mut app);
    assert!(!app.question_app.open);
    assert!(question_app::typing_pause_deadline(&app).is_some());

    app.chat_input.last_keystroke = None;
    question_app::show_pending(&mut app);
    assert!(app.question_app.open);
}

#[tokio::test]
async fn a_rejected_answer_reopens_the_question_and_a_rejected_cancel_drops_it() {
    let mut wired = at_root(Wired::refusing());
    ask(&mut wired.app, "q1", json!("child"));

    answer_question(&mut wired.app, &wired.client);
    let event = wired.events.recv().await.expect("answer reply");
    ui_event::apply(&mut wired.app, &wired.client, event);
    assert!(wired.app.question_app.open);
    assert_eq!(errors(&wired.app).len(), 1);
    assert_eq!(wired.app.view.loading.label(), TITLE);

    wired.app.question_app.mount_time = None;
    question_app::cancel(&mut wired.app, &wired.client);
    let event = wired.events.recv().await.expect("cancel reply");
    ui_event::apply(&mut wired.app, &wired.client, event);
    assert!(!wired.app.question_app.open);
    assert!(wired.app.question_app.pending.is_empty());
    assert_ne!(wired.app.view.loading.label(), TITLE);
}

#[tokio::test]
async fn a_rejected_answer_is_not_reopened_twice_after_a_redelivery() {
    let mut wired = at_root(Wired::refusing());
    ask(&mut wired.app, "q1", json!("child"));
    answer_question(&mut wired.app, &wired.client);
    ask(&mut wired.app, "q1", json!("child"));

    let event = wired.events.recv().await.expect("answer reply");
    ui_event::apply(&mut wired.app, &wired.client, event);

    assert!(wired.app.question_app.open);
    assert!(wired.app.question_app.pending.is_empty());
}

#[test]
fn closing_a_question_keeps_a_pending_approval_flagged() {
    let mut app = root_app();
    ask(&mut app, "q1", json!("child"));
    assert!(approval::on_callback_call(
        &mut app,
        &callback("approval", "a1", json!("child"))
    ));
    let label = app.view.loading.label().to_owned();

    question_app::dismiss(
        &mut app,
        &question_app::QuestionSource::Callback(CallbackAddress {
            callback_id: "q1".into(),
            session_id: Some("child".into()),
        }),
    );

    assert_eq!(app.view.loading.label(), label);
}

#[test]
fn results_prefer_the_callback_session_over_the_fallback() {
    let output = CallbackOutput::denial("approval").unwrap();
    let address = CallbackAddress {
        callback_id: "c1".into(),
        session_id: Some("child".into()),
    };
    let params = address.result_params(Some(ROOT), &output).unwrap();
    assert_eq!(params["sessionId"], "child");
    let address = CallbackAddress {
        session_id: None,
        ..address
    };
    assert_eq!(
        address.result_params(Some(ROOT), &output).unwrap()["sessionId"],
        ROOT
    );
    assert!(address.result_params(None, &output).is_none());
}

#[tokio::test]
async fn headless_denies_every_advertised_kind_at_the_session_that_asked() {
    for kind in CALLBACK_KINDS {
        let (notification_tx, _notifications) = mpsc::channel(1);
        let (writer_tx, mut writer) = mpsc::unbounded_channel();
        let pending = Pending::default();
        let active_session: ActiveSession = Arc::new(Mutex::new(Some(ROOT.to_owned())));
        let next_request_id = AtomicU64::new(1);

        callback::handle_server_request(
            1,
            server_method::CALLBACK_CALL,
            Some(callback(kind, "c1", json!("child"))),
            callback::DenyWiring {
                pending: &pending,
                notif_tx: &notification_tx,
                to_writer: &writer_tx,
                next_request_id: &next_request_id,
                active_session: &active_session,
            },
            true,
        )
        .await;

        let _ack = writer.recv().await.unwrap().expect("ack frame");
        let deny: Value =
            serde_json::from_str(&writer.recv().await.unwrap().expect("deny frame")).unwrap();
        assert_eq!(deny["params"]["sessionId"], "child", "{kind}");
        assert_eq!(deny["params"]["result"]["output"]["type"], *kind);
    }
}
