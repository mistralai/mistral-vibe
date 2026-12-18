//! A queued prompt the server took never strands the loader: a resync, a start-less end and a pause settle it.

use serde_json::{json, Value};
use vibe_rs::app::Status;
use vibe_rs::message_queue::{self as mq, Cancel};
use vibe_rs::server::{notification, PublicSessionState};
use vibe_rs::session_state::{self, Adopt};
use vibe_rs::ui_event;

use crate::support::queued;
use crate::support::wired::Wired;

fn queue_item(id: &str) -> Value {
    json!({"id": format!("q-{id}"), "entries": [{
        "role": "user", "entryId": id,
        "content": [{"type": "text", "text": id}]
    }]})
}

fn queue_updated(wired: &mut Wired, paused: bool, items: &[&str]) {
    let items: Vec<Value> = items.iter().map(|id| queue_item(id)).collect();
    wired.notify(
        notification::TURN_QUEUE_UPDATED,
        json!({"sessionId": "session", "queue": {"paused": paused, "items": items}}),
    );
}

/// An idle session whose sent prompts `ids` wait for the server to start them.
fn waiting(mut wired: Wired, ids: &[&str]) -> Wired {
    for id in ids {
        wired.app.queue.items.push(queued(id, id));
    }
    mq::follow(&mut wired.app);
    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));
    wired
}

#[tokio::test]
async fn a_resync_after_missed_starts_lands_idle() {
    let mut wired = waiting(Wired::ready(), &["a", "b"]);
    let state: PublicSessionState = serde_json::from_value(json!({
        "eventId": 1,
        "session": {"id": "session"},
        "turns": [{"id": "t2", "queueItemId": "q-b"}],
        "turnQueue": {"paused": false, "items": []},
    }))
    .unwrap();

    session_state::adopt(&mut wired.app, &wired.client, &state, Adopt::Resync);

    assert!(wired.app.queue.items.is_empty());
    assert!(!mq::runs_next(&wired.app));
    assert!(matches!(wired.app.session.status, Status::Ready));
}

#[tokio::test]
async fn a_resync_settles_a_promotion_whose_start_was_missed() {
    let mut wired = waiting(Wired::ready(), &["a", "b"]);
    queue_updated(&mut wired, false, &["b"]);
    assert!(mq::runs_next(&wired.app));
    let state: PublicSessionState = serde_json::from_value(json!({
        "eventId": 1,
        "session": {"id": "session"},
        "turns": [{"id": "t2", "queueItemId": "q-b"}],
        "turnQueue": {"paused": false, "items": []},
    }))
    .unwrap();

    session_state::adopt(&mut wired.app, &wired.client, &state, Adopt::Resync);

    assert!(wired.app.queue.items.is_empty());
    assert!(!mq::runs_next(&wired.app));
    assert!(matches!(wired.app.session.status, Status::Ready));
}

#[tokio::test]
async fn a_promoted_prompt_that_fails_before_starting_lands_idle() {
    let mut wired = waiting(Wired::ready(), &["x"]);
    queue_updated(&mut wired, false, &[]);
    assert!(mq::runs_next(&wired.app));

    let turn = json!({"id": "t-x", "status": "failed", "queueItemId": "q-x"});
    wired.notify(
        notification::TURN_COMPLETED,
        json!({"sessionId": "session", "turn": turn}),
    );

    assert!(!mq::runs_next(&wired.app));
    assert!(matches!(wired.app.session.status, Status::Ready));
}

#[tokio::test]
async fn an_interrupt_on_a_queue_the_server_then_holds_does_not_outlive_the_resume() {
    let mut wired = waiting(Wired::ready(), &["a"]);
    mq::cancel_unstarted(&mut wired.app);
    assert_eq!(
        wired.app.queue.cancelled,
        Some(Cancel::Prompt("q-a".into()))
    );

    queue_updated(&mut wired, true, &["a"]);
    assert!(wired.app.queue.cancelled.is_none());

    mq::resume(&mut wired.app, &wired.client);
    wired.notify(
        notification::TURN_STARTED,
        json!({"sessionId": "session", "turn": {"id": "t-a", "queueItemId": "q-a"}}),
    );
    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));
    let sent = wired.sent_methods().await;
    assert!(
        !sent.iter().any(|method| method.contains("interrupt")),
        "{sent:?}"
    );
}

#[tokio::test]
async fn a_refused_resume_keeps_the_queue_held_and_idle() {
    let mut wired = Wired::refusing();
    wired.app.queue.items.push(queued("a", "a"));
    wired.app.queue.paused = true;

    mq::resume(&mut wired.app, &wired.client);
    let answer = wired.events.recv().await.expect("resume answer");
    ui_event::apply(&mut wired.app, &wired.client, answer);

    assert!(wired.app.queue.paused);
    assert!(matches!(wired.app.session.status, Status::Ready));
}
