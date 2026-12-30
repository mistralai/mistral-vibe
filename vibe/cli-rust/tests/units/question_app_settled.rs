//! A question settled by another route (another client, an interrupt, a resync) closes.

use serde_json::{json, Value};
use std::time::Duration;

use vibe_rs::app::App;
use vibe_rs::question_app::{self, QuestionSource};
use vibe_rs::server::{notification, server_method};

use crate::feedback_support::warnings;
use crate::support::notify;
use crate::support::wired::{generating, Wired};

const ROOT: &str = "root";
const TITLE: &str = "Asking question";

fn app() -> App {
    let mut app = App::default();
    app.set_session_id(ROOT.into());
    app.set_status(generating());
    app
}

fn callback(callback_id: &str, session_id: &str) -> Value {
    with_questions(
        callback_id,
        session_id,
        json!([{"question": "Proceed?", "options": [{"label": "Yes"}]}]),
    )
}

fn with_questions(callback_id: &str, session_id: &str, questions: Value) -> Value {
    json!({
        "id": callback_id,
        "type": "callback",
        "callbackId": callback_id,
        "sessionId": session_id,
        "title": TITLE,
        "generationStatus": "in_progress",
        "detail": {
            "kind": "user_input",
            "request": {"questions": questions},
        },
        "state": {"status": "open"},
    })
}

/// The server records the question in history, then delivers it.
fn ask(app: &mut App, callback_id: &str, session_id: &str) {
    deliver(app, callback(callback_id, session_id));
}

fn deliver(app: &mut App, entry: Value) {
    if entry["sessionId"] == ROOT {
        notify(
            app,
            notification::HISTORY_ENTRY_ADDED,
            json!({"entry": entry.clone()}),
        );
    }
    notify(
        app,
        server_method::CALLBACK_CALL,
        json!({"callback": entry}),
    );
}

fn settle(app: &mut App, callback_id: &str, session_id: &str, state: Value) {
    notify(
        app,
        notification::HISTORY_ENTRY_UPDATED,
        json!({
            "sessionId": session_id,
            "entryId": callback_id,
            "patch": [
                {"op": "replace", "path": "/generationStatus", "value": "completed"},
                {"op": "replace", "path": "/state", "value": state},
            ],
        }),
    );
}

fn answered() -> Value {
    json!({
        "status": "answered",
        "output": {"type": "user_input", "result": {"answers": [], "cancelled": false}},
    })
}

fn cancelled() -> Value {
    json!({"status": "cancelled", "reason": "Turn interrupted"})
}

fn expired() -> Value {
    json!({"status": "expired"})
}

fn open_callback(app: &App) -> Option<&str> {
    let QuestionSource::Callback(address) = app.question_app.source.as_ref()?;
    app.question_app
        .open
        .then_some(address.callback_id.as_str())
}

#[test]
fn a_question_answered_by_another_client_closes_without_a_notice() {
    let mut app = app();
    ask(&mut app, "q1", ROOT);
    assert_eq!(open_callback(&app), Some("q1"));
    assert_eq!(app.view.loading.label(), TITLE);

    settle(&mut app, "q1", ROOT, answered());

    assert!(!app.question_app.open);
    assert_ne!(app.view.loading.label(), TITLE);
    assert!(warnings(&app).is_empty());
}

#[test]
fn a_cancelled_question_closes_with_a_notice_and_opens_the_next_one() {
    let mut app = app();
    ask(&mut app, "q1", ROOT);
    ask(&mut app, "q2", ROOT);

    settle(&mut app, "q1", ROOT, cancelled());

    assert_eq!(open_callback(&app), Some("q2"));
    assert_eq!(warnings(&app), ["Question closed before you answered"]);
}

#[test]
fn a_diffed_patch_cancelling_a_question_closes_it_with_a_notice() {
    let mut app = app();
    ask(&mut app, "q1", ROOT);

    notify(
        &mut app,
        notification::HISTORY_ENTRY_UPDATED,
        json!({
            "sessionId": ROOT,
            "entryId": "q1",
            "patch": [
                {"op": "replace", "path": "/generationStatus", "value": "completed"},
                {"op": "replace", "path": "/state/status", "value": "cancelled"},
                {"op": "add", "path": "/state/reason", "value": "Turn interrupted"},
            ],
        }),
    );

    assert!(!app.question_app.open);
    assert_eq!(warnings(&app), ["Question closed before you answered"]);
}

#[test]
fn a_settlement_closes_only_the_question_of_its_session_under_a_shared_id() {
    let mut app = app();
    // A provider without tool call ids asks both sessions under the same callback id.
    ask(&mut app, "user-input-tool_call_0", ROOT);
    ask(&mut app, "user-input-tool_call_0", "child");
    assert_eq!(app.question_app.pending.len(), 1);

    settle(&mut app, "user-input-tool_call_0", "child", answered());

    assert_eq!(open_callback(&app), Some("user-input-tool_call_0"));
    assert!(app.question_app.pending.is_empty());
}

#[test]
fn another_session_sending_events_keeps_the_order_of_a_subagent_not_shown_yet() {
    let mut app = app();
    let event = |app: &mut App, session_id: &str, event_id: u64, entry: Value| {
        let params = json!({"sessionId": session_id, "eventId": event_id, "entry": entry});
        notify(app, notification::HISTORY_ENTRY_ADDED, params);
    };
    // A subagent the shown session does not list yet records its question's entry at 5.
    event(&mut app, "child", 5, callback("q1", "child"));
    let other = json!({
        "id": "m1", "type": "message", "role": "assistant", "sessionId": "other",
        "content": [{"type": "text", "text": "hi"}],
    });
    event(&mut app, "other", 1, other);
    notify(
        &mut app,
        server_method::CALLBACK_CALL,
        json!({"callback": callback("q1", "child")}),
    );

    // The settlement of an earlier question under the same id, replayed after a read.
    let earlier = json!({"sessionId": "child", "eventId": 3, "entryId": "q1", "patch": [
        {"op": "replace", "path": "/generationStatus", "value": "completed"},
        {"op": "replace", "path": "/state", "value": answered()},
    ]});
    notify(&mut app, notification::HISTORY_ENTRY_UPDATED, earlier);

    assert_eq!(open_callback(&app), Some("q1"));
}

#[test]
fn a_queued_question_settled_elsewhere_never_opens() {
    let mut app = app();
    ask(&mut app, "q1", ROOT);
    ask(&mut app, "q2", ROOT);

    settle(&mut app, "q2", ROOT, answered());
    settle(&mut app, "q1", ROOT, answered());

    assert!(!app.question_app.open);
    assert!(app.question_app.pending.is_empty());
}

#[test]
fn another_callback_settling_leaves_the_open_question() {
    let mut app = app();
    ask(&mut app, "q1", ROOT);

    settle(&mut app, "other", ROOT, answered());

    assert_eq!(open_callback(&app), Some("q1"));
}

#[test]
fn a_stopped_subagent_question_closes_once_with_the_subagent_notice() {
    let mut app = app();
    ask(&mut app, "q1", "child");

    settle(&mut app, "q1", "child", cancelled());
    notify(
        &mut app,
        notification::CHILD_SESSION_UPDATED,
        json!({"childSession": {
            "id": "child", "name": "explore-1", "agentType": "explore",
            "status": {"type": "idle"}, "createdAt": 0, "updatedAt": 0,
        }}),
    );

    assert!(!app.question_app.open);
    assert_eq!(
        warnings(&app),
        ["Question closed: the subagent stopped before you answered"]
    );
}

#[test]
fn a_snapshot_without_the_callback_closes_the_root_question_only() {
    let mut app = app();
    ask(&mut app, "q-root", ROOT);
    ask(&mut app, "q-child", "child");

    notify(
        &mut app,
        notification::SESSION_SNAPSHOT,
        json!({"sessionId": ROOT, "state": {
            "eventId": 9,
            "session": {"id": ROOT},
            "activeCallbacks": [],
        }}),
    );

    assert_eq!(open_callback(&app), Some("q-child"));
}

#[test]
fn a_snapshot_still_listing_the_callback_keeps_the_question() {
    let mut app = app();
    ask(&mut app, "q1", ROOT);

    notify(
        &mut app,
        notification::SESSION_SNAPSHOT,
        json!({"sessionId": ROOT, "state": {
            "eventId": 9,
            "session": {"id": ROOT},
            "activeCallbacks": [callback("q1", ROOT)],
        }}),
    );

    assert_eq!(open_callback(&app), Some("q1"));
}

#[test]
fn an_expired_subagent_question_closes_with_the_closed_notice() {
    let mut app = app();
    ask(&mut app, "q1", "child");

    settle(&mut app, "q1", "child", expired());

    assert!(!app.question_app.open);
    assert_eq!(warnings(&app), ["Question closed before you answered"]);
}

#[test]
fn a_question_settled_mid_answer_leaves_nothing_to_the_next_one() {
    let mut app = app();
    let questions = json!([
        {"question": "Which file?", "options": [{"label": "a.rs"}, {"label": "b.rs"}]},
        {"question": "Which test?", "options": [{"label": "unit"}, {"label": "e2e"}]},
    ]);
    deliver(&mut app, with_questions("q1", ROOT, questions));
    question_app::switch_question(&mut app, 1);
    let other = question_app::other_option_idx(&app).unwrap();
    question_app::navigate_to_option(&mut app, other);
    question_app::paste_other(&mut app, "my own answer");

    settle(&mut app, "q1", ROOT, answered());

    assert!(!app.question_app.open);
    assert_eq!(app.view.loading.action_required(), None);
    ask(&mut app, "q2", ROOT);
    let state = &app.question_app;
    assert_eq!(open_callback(&app), Some("q2"));
    assert_eq!(state.current_question_idx, 0);
    assert_eq!(state.list.selected(), 0);
    assert!(state.other_texts.is_empty());
    assert_eq!(state.other_cursor, 0);
    assert!(state.answers.is_empty());
    assert_eq!(app.view.loading.action_required(), Some(TITLE));
}

/// Answer the open question with its first option, as Enter does once the grace period is over.
fn answer_locally(cli: &mut Wired) {
    cli.app.question_app.mount_time = None;
    question_app::select(&mut cli.app, &cli.client);
}

/// The reply to the answer's `callback/result`, once the stub server answered it.
async fn apply_reply(cli: &mut Wired) {
    let event = tokio::time::timeout(Duration::from_secs(5), cli.events.recv())
        .await
        .expect("the answer's reply within 5s")
        .expect("the event channel is open");
    vibe_rs::ui_event::apply(&mut cli.app, &cli.client, event);
}

#[tokio::test(flavor = "current_thread")]
async fn a_settle_between_a_local_answer_and_its_reply_reopens_nothing() {
    let mut cli = Wired::generating();
    cli.app.set_session_id(ROOT.into());
    deliver(&mut cli.app, callback("q1", ROOT));
    answer_locally(&mut cli);
    assert!(!cli.app.question_app.open);

    settle(&mut cli.app, "q1", ROOT, answered());
    apply_reply(&mut cli).await;

    assert!(!cli.app.question_app.open);
    assert!(cli.app.question_app.pending.is_empty());
    assert_eq!(cli.app.view.loading.action_required(), None);
    assert!(warnings(&cli.app).is_empty());
    ask(&mut cli.app, "q2", ROOT);
    assert_eq!(open_callback(&cli.app), Some("q2"));
    assert_eq!(cli.app.question_app.current_question_idx, 0);
}

#[tokio::test(flavor = "current_thread")]
async fn a_closed_question_is_no_longer_tracked() {
    let mut cli = Wired::generating();
    cli.app.set_session_id(ROOT.into());
    deliver(&mut cli.app, callback("q1", ROOT));
    deliver(&mut cli.app, callback("q2", ROOT));
    deliver(&mut cli.app, callback("q3", ROOT));
    let tracked = |app: &App| {
        let mut ids: Vec<String> = app
            .question_app
            .asked
            .keys()
            .map(|(_, id)| id.clone())
            .collect();
        ids.sort();
        ids
    };
    assert_eq!(tracked(&cli.app), ["q1", "q2", "q3"]);

    settle(&mut cli.app, "q3", ROOT, answered());
    assert_eq!(tracked(&cli.app), ["q1", "q2"]);
    answer_locally(&mut cli);
    assert_eq!(tracked(&cli.app), ["q2"]);
    settle(&mut cli.app, "q2", ROOT, cancelled());
    assert!(tracked(&cli.app).is_empty());
}

fn assistant_added(app: &mut App, event_id: u64, id: &str) {
    let added = json!({"sessionId": ROOT, "eventId": event_id, "entry": {
        "id": id, "type": "message", "role": "assistant", "sessionId": ROOT,
        "content": [{"type": "text", "text": "still thinking"}],
    }});
    notify(app, notification::HISTORY_ENTRY_ADDED, added);
}

/// Ask `q1` after event 3, answer it locally, receive event 7, then reopen it as a rejected
/// answer does.
fn reopen_after_a_rejected_answer(cli: &mut Wired) {
    cli.app.set_session_id(ROOT.into());
    assistant_added(&mut cli.app, 3, "m0");
    deliver(&mut cli.app, callback("q1", ROOT));
    answer_locally(cli);
    assistant_added(&mut cli.app, 7, "m1");
    // The server refused the answer; the callback is still open there.
    let request =
        serde_json::from_value(callback("q1", ROOT)["detail"]["request"].clone()).unwrap();
    let address = vibe_rs::server::CallbackAddress {
        callback_id: "q1".into(),
        session_id: Some(ROOT.into()),
    };
    let answer = cli.app.question_app.answers_sent;
    question_app::apply_event(
        &mut cli.app,
        question_app::Event {
            reply: Err("[internal] answer not recorded".into()),
            retry: Some((address, request)),
            answered: Some(((ROOT.into(), "q1".into()), answer)),
        },
    );
    assert_eq!(open_callback(&cli.app), Some("q1"));
}

/// A snapshot at `event_id` with no open callback and `history` as its page.
fn snapshot(app: &mut App, event_id: u64, history: Vec<Value>) {
    notify(
        app,
        notification::SESSION_SNAPSHOT,
        json!({"sessionId": ROOT, "state": {
            "eventId": event_id,
            "session": {"id": ROOT},
            "history": history,
            "activeCallbacks": [],
        }}),
    );
}

fn settled_entry(callback_id: &str, session_id: &str, state: Value) -> Value {
    let mut entry = callback(callback_id, session_id);
    entry["generationStatus"] = json!("completed");
    entry["state"] = state;
    entry
}

#[tokio::test(flavor = "current_thread")]
async fn a_question_reopened_after_a_rejected_answer_outlives_only_a_snapshot_before_its_ask() {
    let mut cli = Wired::generating();
    reopen_after_a_rejected_answer(&mut cli);

    snapshot(&mut cli.app, 2, Vec::new());
    assert_eq!(open_callback(&cli.app), Some("q1"));

    // Older than the reopening but after the ask, with no settled entry on its page.
    snapshot(&mut cli.app, 5, Vec::new());
    assert_eq!(open_callback(&cli.app), None);
}

#[tokio::test(flavor = "current_thread")]
async fn an_older_snapshot_showing_the_reopened_question_settled_closes_it() {
    let mut cli = Wired::generating();
    reopen_after_a_rejected_answer(&mut cli);

    snapshot(
        &mut cli.app,
        5,
        vec![settled_entry("q1", ROOT, cancelled())],
    );

    assert_eq!(open_callback(&cli.app), None);
    assert_eq!(warnings(&cli.app), ["Question closed before you answered"]);
}

#[test]
fn the_newest_entry_of_a_reused_callback_id_decides_the_notice() {
    let mut app = app();
    ask(&mut app, "q1", ROOT);

    let page = vec![
        settled_entry("q1", ROOT, cancelled()),
        settled_entry("q1", ROOT, answered()),
    ];
    snapshot(&mut app, 9, page);

    assert!(!app.question_app.open);
    assert!(warnings(&app).is_empty());
}

#[test]
fn questions_sharing_a_callback_id_closed_by_a_snapshot_say_so_once() {
    let mut app = app();
    ask(&mut app, "q1", ROOT);
    // An older server omits the session: the same callback is queued under a second address.
    let mut unaddressed = callback("q1", ROOT);
    unaddressed.as_object_mut().unwrap().remove("sessionId");
    deliver(&mut app, unaddressed);
    assert_eq!(app.question_app.pending.len(), 1);

    snapshot(&mut app, 9, vec![settled_entry("q1", ROOT, cancelled())]);

    assert!(!app.question_app.open);
    assert!(app.question_app.pending.is_empty());
    assert_eq!(warnings(&app), ["Question closed before you answered"]);
}

#[tokio::test(flavor = "current_thread")]
async fn a_later_settlement_closes_a_question_reopened_after_a_rejected_answer() {
    let mut cli = Wired::generating();
    reopen_after_a_rejected_answer(&mut cli);

    let answered = json!({"sessionId": ROOT, "eventId": 8, "entryId": "q1", "patch": [
        {"op": "replace", "path": "/state", "value": answered()},
    ]});
    notify(&mut cli.app, notification::HISTORY_ENTRY_UPDATED, answered);

    assert_eq!(open_callback(&cli.app), None);
}
