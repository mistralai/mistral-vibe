//! A queued `/compact` survives the interrupts the user sends to run something now: Enter to compact, Tab to run a waiting command.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::commands::compact_queue;
use vibe_rs::commands::{gate, waiting};
use vibe_rs::server::{notification, PublicGoal};

use crate::feedback_support::notice_text;
use crate::support::wired::Wired;
use crate::support::{ctrl, message, queued, queued_texts};

/// A turn `t-1` running in a session with history, `/compact` queued behind it.
fn compact_queued() -> Wired {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("t-1".into());
    wired
        .app
        .view
        .transcript
        .add(&json!({"entry": message("m-1", "user", "hello")}));
    assert!(!wired.submit("/compact keep the plan"));
    wired
}

fn compact_requests(wired: &mut Wired) -> impl std::future::Future<Output = Vec<Value>> + '_ {
    requests(wired, "session/compact")
}

fn turn_ended(wired: &mut Wired, status: &str) {
    turn_ended_as(wired, "t-1", status);
}

fn turn_ended_as(wired: &mut Wired, id: &str, status: &str) {
    let turn = json!({"id": id, "sessionId": "session", "status": status});
    wired.notify(
        notification::TURN_COMPLETED,
        json!({"sessionId": "session", "turn": turn}),
    );
}

async fn requests(wired: &mut Wired, method: &str) -> Vec<Value> {
    wired
        .sent_frames()
        .await
        .into_iter()
        .filter(|frame| frame["method"] == method)
        .collect()
}

#[tokio::test]
async fn enter_interrupts_the_turn_and_compacts_once_it_ends() {
    let mut wired = compact_queued();
    assert!(!wired.submit("after"));
    assert!(compact_queue::runs_now(&wired.app));

    assert!(!wired.submit(""));

    assert_eq!(requests(&mut wired, "turn/interrupt").await.len(), 1);
    assert!(compact_queue::kept_through_interrupt(&wired.app));
    assert!(requests(&mut wired, "session/compact").await.is_empty());

    turn_ended(&mut wired, "interrupted");

    let compacts = requests(&mut wired, "session/compact").await;
    assert_eq!(compacts.len(), 1);
    assert_eq!(compacts[0]["params"]["extraInstructions"], "keep the plan");
    assert!(vibe_rs::operation::compacting(&wired.app));
    assert_eq!(notice_text(&wired.app), None);
    assert_eq!(queued_texts(&wired.app), ["after"], "held until it ends");
}

#[tokio::test]
async fn ctrl_c_still_cancels_the_compact_enter_interrupted_for() {
    let mut wired = compact_queued();
    assert!(!wired.submit(""));
    assert!(compact_queue::kept_through_interrupt(&wired.app));

    wired.send_key(ctrl('c'));
    assert!(!compact_queue::is_queued(&wired.app));
    turn_ended(&mut wired, "interrupted");

    assert!(requests(&mut wired, "session/compact").await.is_empty());
}

#[tokio::test]
async fn enter_steers_an_accepted_prompt_ahead_instead_of_interrupting() {
    let mut wired = compact_queued();
    wired.app.queue.items.insert(0, queued("before", "before"));
    assert!(!compact_queue::runs_now(&wired.app));

    assert!(!wired.submit(""));

    assert_eq!(
        requests(&mut wired, "session/turn/queue/steer").await.len(),
        1
    );
    assert!(requests(&mut wired, "turn/interrupt").await.is_empty());
    assert!(compact_queue::is_queued(&wired.app));
}

/// A paused queue takes an empty Enter as "resume": the header must not offer to compact.
#[tokio::test]
async fn enter_resumes_a_paused_queue_instead_of_compacting() {
    let mut wired = compact_queued();
    wired.app.queue.paused = true;
    assert!(!compact_queue::runs_now(&wired.app));

    assert!(!wired.submit(""));

    assert!(!wired.app.queue.paused);
    assert!(requests(&mut wired, "turn/interrupt").await.is_empty());
    assert!(!compact_queue::kept_through_interrupt(&wired.app));
}

#[tokio::test]
async fn tab_does_not_touch_the_queued_compact() {
    let mut wired = compact_queued();
    wired.press(KeyCode::Tab);
    assert!(requests(&mut wired, "turn/interrupt").await.is_empty());
}

#[tokio::test]
async fn tab_running_a_waiting_command_keeps_the_compact_behind_the_prompt_ahead() {
    let mut wired = compact_queued();
    wired.app.queue.items.insert(0, queued("coucou", "coucou"));
    assert!(!wired.submit("/config"));
    assert_eq!(waiting::next_command(&wired.app), Some("/config"));

    wired.press(KeyCode::Tab);
    turn_ended(&mut wired, "interrupted");

    assert_eq!(requests(&mut wired, "turn/interrupt").await.len(), 1);
    assert!(compact_queue::is_queued(&wired.app));
    assert!(!compact_queue::kept_through_interrupt(&wired.app));
    assert_eq!(notice_text(&wired.app), None);
    assert!(requests(&mut wired, "session/compact").await.is_empty());

    let turn = json!({"id": "t-2", "sessionId": "session", "queueItemId": "q-coucou"});
    wired.notify(
        notification::TURN_STARTED,
        json!({"sessionId": "session", "turn": turn}),
    );
    turn_ended_as(&mut wired, "t-2", "completed");

    assert_eq!(requests(&mut wired, "session/compact").await.len(), 1);
}

#[tokio::test]
async fn a_failed_end_of_the_interrupted_turn_still_compacts() {
    let mut wired = compact_queued();
    assert!(!wired.submit(""));

    turn_ended(&mut wired, "failed");

    assert_eq!(compact_requests(&mut wired).await.len(), 1);
    assert_eq!(notice_text(&wired.app), None);
}

#[tokio::test]
async fn a_cut_stream_ending_the_interrupted_turn_compacts_instead_of_retrying() {
    let mut wired = compact_queued();
    assert!(!wired.submit(""));
    let cut = json!({"id": "t-1", "sessionId": "session", "status": "failed",
        "error": {"code": "incomplete_stream", "message": "cut"}});
    wired.notify(
        notification::TURN_COMPLETED,
        json!({"sessionId": "session", "turn": cut}),
    );

    assert_eq!(compact_requests(&mut wired).await.len(), 1);
    assert!(requests(&mut wired, "turn/start").await.is_empty());
    assert_eq!(wired.app.session.incomplete_stream_retries, 0);
    assert_eq!(notice_text(&wired.app), None);
}

#[tokio::test]
async fn ctrl_c_during_the_interrupt_removes_the_held_prompt_before_the_compact() {
    let mut wired = compact_queued();
    assert!(!wired.submit(""));
    assert!(!wired.submit("after"));

    wired.send_key(ctrl('c'));
    assert!(wired.app.queue.is_empty());
    assert!(compact_queue::is_queued(&wired.app));

    wired.send_key(ctrl('c'));
    assert!(!compact_queue::is_queued(&wired.app));
}

#[tokio::test]
async fn enter_leaves_a_goal_turn_running() {
    let mut wired = compact_queued();
    let goal: PublicGoal = serde_json::from_value(json!({
        "goalId": "goal-1", "revision": 1, "objective": "Ship it", "status": "active",
    }))
    .unwrap();
    vibe_rs::goal::adopt(&mut wired.app, Some(Box::new(goal)), true);

    assert!(!compact_queue::runs_now(&wired.app));
    assert!(!wired.submit(""));
    assert!(requests(&mut wired, "turn/interrupt").await.is_empty());
}

/// Before the turn starts, neither Enter nor Tab interrupts it: a turn not started yet may never end to release the `/compact`.
#[tokio::test]
async fn nothing_runs_now_before_the_turn_starts() {
    let mut wired = compact_queued();
    wired.app.session.active_turn_id = None;
    assert!(!wired.submit("/config"));

    assert!(!compact_queue::runs_now(&wired.app));
    assert!(!gate::tab_runs(&wired.app));
    wired.press(KeyCode::Tab);

    assert!(!compact_queue::kept_through_interrupt(&wired.app));
    assert!(compact_queue::is_queued(&wired.app));
    assert_eq!(waiting::next_command(&wired.app), Some("/config"));
}

fn cancel_actions(wired: &mut Wired, press: impl FnOnce(&mut Wired)) -> Vec<Value> {
    let (tx, mut rx) = tokio::sync::mpsc::channel(vibe_rs::telemetry::TELEMETRY_CHANNEL_CAP);
    wired.app.telemetry_tx = Some(tx);
    press(wired);
    std::iter::from_fn(|| rx.try_recv().ok())
        .filter(|event| event.name == vibe_rs::telemetry::event::USER_CANCELLED_ACTION)
        .map(|event| event.properties["action"].clone())
        .collect()
}

#[tokio::test]
async fn each_run_now_records_its_own_cancel_action() {
    let mut wired = compact_queued();
    let actions = cancel_actions(&mut wired, |wired| assert!(!wired.submit("")));
    assert_eq!(actions, [json!("interrupt_to_compact")]);

    let mut wired = compact_queued();
    assert!(!wired.submit("/config"));
    let actions = cancel_actions(&mut wired, |wired| {
        wired.press(KeyCode::Tab);
    });
    assert_eq!(actions, [json!("interrupt_to_run_command")]);
}

#[tokio::test]
async fn enter_on_an_unanswered_turn_keeps_its_prompt_and_compacts() {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("t-1".into());
    let mut prompt = message("m-1", "user", "hello");
    prompt["turnId"] = json!("t-1");
    wired.app.view.transcript.add(&json!({"entry": prompt}));
    assert!(!wired.submit("/compact"));

    assert!(!wired.submit(""));
    turn_ended(&mut wired, "interrupted");

    assert!(!wired.app.session.take_back_sent);
    assert_eq!(compact_requests(&mut wired).await.len(), 1);
}
