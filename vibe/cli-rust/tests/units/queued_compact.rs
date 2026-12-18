//! A `/compact` typed during a turn waits behind it and the prompts queued before it, and holds later prompts.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::Status;
use vibe_rs::commands::reply::Reply;
use vibe_rs::commands::{compact, compact_queue, submission};
use vibe_rs::message_queue::{self as message_queue, QueueEvent, QueueItem};
use vibe_rs::server::{notification, HistoryEntry, PublicGoal, PublicSessionState};

use crate::feedback_support::notice_text;
use crate::support::wired::Wired;
use crate::support::{ctrl, message, queued, queued_texts};

/// A turn `t-1` running in a session that has history to compact.
fn busy() -> Wired {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("t-1".into());
    wired
        .app
        .view
        .transcript
        .add(&json!({"entry": message("m-1", "user", "hello")}));
    wired
}

fn turn_completed(wired: &mut Wired, id: &str) {
    turn_ended(wired, id, "completed");
}

fn turn_ended(wired: &mut Wired, id: &str, status: &str) {
    let turn = json!({"id": id, "sessionId": "session", "status": status});
    wired.notify(
        notification::TURN_COMPLETED,
        json!({"sessionId": "session", "turn": turn}),
    );
}

fn pending_texts(wired: &Wired) -> Vec<String> {
    wired
        .app
        .view
        .transcript
        .lines()
        .filter(|line| line.pending)
        .filter_map(|line| match line.entry {
            HistoryEntry::Message(message) => Some(message.text("\n")),
            _ => None,
        })
        .collect()
}

async fn compact_requests(wired: &mut Wired) -> Vec<Value> {
    requests(wired, "session/compact").await
}

async fn requests(wired: &mut Wired, method: &str) -> Vec<Value> {
    wired
        .sent_frames()
        .await
        .into_iter()
        .filter(|frame| frame["method"] == method)
        .collect()
}

/// Apply `reply` to the compaction in flight, as its answer landing does.
fn apply_reply(wired: &mut Wired, reply: Reply) {
    let operation = wired.app.operation.clone().expect("a compaction in flight");
    vibe_rs::commands::reply::apply(&mut wired.app, &wired.client, operation, reply);
}

/// A busy session with `/compact` queued and the prompt `after` held behind it.
async fn held_behind_compact() -> Wired {
    let mut wired = busy();
    assert!(!wired.submit("/compact"));
    assert!(!wired.submit("after"));
    assert!(requests(&mut wired, "workspace/prompt/prepare")
        .await
        .is_empty());
    wired
}

#[tokio::test]
async fn compact_typed_during_a_turn_is_queued_and_runs_when_the_turn_ends() {
    let mut wired = busy();

    assert!(!wired.submit("/compact keep the plan"));

    assert_eq!(notice_text(&wired.app), None);
    assert!(wired.app.chat_input.full_text().is_empty());
    assert_eq!(pending_texts(&wired), ["/compact keep the plan"]);
    assert!(compact_requests(&mut wired).await.is_empty());

    turn_completed(&mut wired, "t-1");

    let requests = compact_requests(&mut wired).await;
    assert_eq!(requests.len(), 1);
    assert_eq!(requests[0]["params"]["extraInstructions"], "keep the plan");
    assert!(vibe_rs::operation::compacting(&wired.app));
    assert!(pending_texts(&wired).is_empty());
}

#[tokio::test]
async fn prompts_queued_before_the_compact_run_first() {
    let mut wired = busy();
    wired.app.queue.items.push(queued("before", "before"));

    assert!(!wired.submit("/compact"));
    turn_completed(&mut wired, "t-1");

    assert!(compact_requests(&mut wired).await.is_empty());
    let turn = json!({"id": "t-2", "sessionId": "session", "queueItemId": "q-before"});
    wired.notify(
        notification::TURN_STARTED,
        json!({"sessionId": "session", "turn": turn}),
    );
    turn_completed(&mut wired, "t-2");

    assert_eq!(compact_requests(&mut wired).await.len(), 1);
}

#[tokio::test]
async fn prompts_typed_after_the_compact_wait_until_it_ends() {
    let mut wired = busy();
    assert!(!wired.submit("/compact"));

    assert!(!wired.submit("after"));
    turn_completed(&mut wired, "t-1");

    assert_eq!(queued_texts(&wired.app), ["after"]);
    let sent = wired.sent_methods().await;
    assert!(sent.contains(&"session/compact".to_owned()), "{sent:?}");
    assert!(
        !sent.contains(&"workspace/prompt/prepare".to_owned()),
        "{sent:?}"
    );
    assert!(!wired.submit("during"));
    assert!(!wired
        .sent_methods()
        .await
        .contains(&"workspace/prompt/prepare".to_owned()));

    let state = serde_json::from_value::<PublicSessionState>(json!({
        "eventId": 5, "session": {"id": "new-session"}, "history": [],
    }))
    .unwrap();
    let reply = Reply::Compacted {
        state: Box::new(state),
        status_id: "status".into(),
    };
    apply_reply(&mut wired, reply);

    assert_eq!(queued_texts(&wired.app), ["after", "during"]);
    let prepared: Vec<Value> = wired
        .sent_frames()
        .await
        .into_iter()
        .filter(|frame| frame["method"] == "workspace/prompt/prepare")
        .collect();
    assert_eq!(prepared.len(), 1, "the held prompts are sent one at a time");
    assert_eq!(prepared[0]["params"]["sessionId"], "new-session");
}

#[tokio::test]
async fn ctrl_c_cancels_the_newest_held_prompt_then_the_queued_compact() {
    let mut wired = busy();
    assert!(!wired.submit("/compact"));
    assert!(!wired.submit("after"));

    wired.send_key(ctrl('c'));
    assert!(wired.app.queue.is_empty());
    assert!(vibe_rs::commands::compact_queue::is_queued(&wired.app));

    wired.send_key(ctrl('c'));
    assert!(!vibe_rs::commands::compact_queue::is_queued(&wired.app));
    assert!(pending_texts(&wired).is_empty());
    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));

    turn_completed(&mut wired, "t-1");
    assert!(compact_requests(&mut wired).await.is_empty());
}

#[tokio::test]
async fn a_second_compact_is_refused_while_one_is_queued() {
    let mut wired = busy();
    assert!(!wired.submit("/compact"));

    assert!(!wired.submit("/compact again"));

    assert_eq!(wired.app.chat_input.full_text(), "/compact again");
    assert!(notice_text(&wired.app)
        .is_some_and(|text| text.starts_with("Slash commands cannot be queued")));
}

#[tokio::test]
async fn a_prompt_typed_during_a_direct_compact_goes_to_the_server_and_survives_it() {
    let mut wired = Wired::ready();
    crate::support::compacting(&mut wired.app);

    assert!(!wired.submit("during"));
    assert_eq!(
        requests(&mut wired, "workspace/prompt/prepare").await.len(),
        1
    );
    wired.app.queue.items[0].queue_item_id = Some("q-during".into());
    let row = wired.app.queue.items[0].message_id.clone();
    let state = serde_json::from_value::<PublicSessionState>(json!({
        "eventId": 5, "session": {"id": "session"}, "history": [],
    }))
    .unwrap();
    compact::apply_manual_compacted(&mut wired.app, &wired.client, "session", state, "status");

    assert_eq!(queued_texts(&wired.app), ["during"]);
    assert!(wired.app.view.transcript.is_pending(&row));
    assert!(requests(&mut wired, "workspace/prompt/prepare")
        .await
        .is_empty());
}

#[tokio::test]
async fn a_goal_started_after_the_compact_was_queued_drops_it() {
    let mut wired = held_behind_compact().await;
    let goal: PublicGoal = serde_json::from_value(json!({
        "goalId": "goal-1", "revision": 1, "objective": "Ship it", "status": "active",
    }))
    .unwrap();
    vibe_rs::goal::adopt(&mut wired.app, Some(Box::new(goal)), true);

    turn_completed(&mut wired, "t-1");

    assert!(!vibe_rs::commands::compact_queue::is_queued(&wired.app));
    assert!(notice_text(&wired.app).is_some_and(|text| text.contains("a goal is running")));
    let sent = wired.sent_methods().await;
    assert!(!sent.contains(&"session/compact".to_owned()), "{sent:?}");
    assert!(
        sent.contains(&"workspace/prompt/prepare".to_owned()),
        "{sent:?}"
    );
}

#[tokio::test]
async fn escape_drops_the_queued_compact_and_sends_the_held_prompts() {
    let mut wired = held_behind_compact().await;

    submission::interrupt_turn(&mut wired.app, &wired.client);

    assert!(!vibe_rs::commands::compact_queue::is_queued(&wired.app));
    assert_eq!(notice_text(&wired.app), None);
    assert_eq!(pending_texts(&wired), ["after"]);
    assert_eq!(
        requests(&mut wired, "workspace/prompt/prepare").await.len(),
        1
    );
    turn_ended(&mut wired, "t-1", "interrupted");
    assert!(compact_requests(&mut wired).await.is_empty());
}

#[tokio::test]
async fn a_failed_turn_drops_the_queued_compact_and_sends_the_held_prompts() {
    let mut wired = held_behind_compact().await;

    turn_ended(&mut wired, "t-1", "failed");

    assert!(!vibe_rs::commands::compact_queue::is_queued(&wired.app));
    assert!(notice_text(&wired.app).is_some_and(|text| text.contains("the turn failed")));
    let sent = wired.sent_methods().await;
    assert!(!sent.contains(&"session/compact".to_owned()), "{sent:?}");
    assert!(
        sent.contains(&"workspace/prompt/prepare".to_owned()),
        "{sent:?}"
    );
}

#[tokio::test]
async fn a_failed_compaction_sends_the_held_prompts() {
    let mut wired = held_behind_compact().await;
    turn_completed(&mut wired, "t-1");
    assert_eq!(compact_requests(&mut wired).await.len(), 1);

    let reply = Reply::CompactError {
        status_id: "status".into(),
        error: "boom".into(),
    };
    apply_reply(&mut wired, reply);

    assert!(!vibe_rs::operation::compacting(&wired.app));
    assert_eq!(
        requests(&mut wired, "workspace/prompt/prepare").await.len(),
        1
    );
}

#[tokio::test]
async fn a_queued_compact_with_no_history_errors_and_sends_the_held_prompts() {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("t-1".into());
    assert!(!wired.submit("/compact"));
    assert!(!wired.submit("after"));

    turn_completed(&mut wired, "t-1");

    assert!(!vibe_rs::operation::compacting(&wired.app));
    let sent = wired.sent_methods().await;
    assert!(!sent.contains(&"session/compact".to_owned()), "{sent:?}");
    assert!(
        sent.contains(&"workspace/prompt/prepare".to_owned()),
        "{sent:?}"
    );
}

#[tokio::test]
async fn a_paused_queue_holds_the_queued_compact() {
    let mut wired = busy();
    wired.app.queue.items.push(queued("before", "before"));
    assert!(!wired.submit("/compact"));

    let item = json!({"id": "q-before", "entries": [{
        "role": "user", "entryId": "before",
        "content": [{"type": "text", "text": "before"}]
    }]});
    wired.notify(
        notification::TURN_QUEUE_UPDATED,
        json!({"sessionId": "session", "queue": {"paused": true, "items": [item]}}),
    );
    turn_completed(&mut wired, "t-1");

    assert!(compact_requests(&mut wired).await.is_empty());
    assert!(vibe_rs::commands::compact_queue::is_queued(&wired.app));
}

#[tokio::test]
async fn compact_is_refused_while_a_goal_runs() {
    let mut wired = busy();
    let goal: PublicGoal = serde_json::from_value(json!({
        "goalId": "goal-1", "revision": 1, "objective": "Ship it", "status": "active",
    }))
    .unwrap();
    vibe_rs::goal::adopt(&mut wired.app, Some(Box::new(goal)), true);

    assert!(!wired.submit("/compact"));

    assert!(!vibe_rs::commands::compact_queue::is_queued(&wired.app));
    assert_eq!(wired.app.chat_input.full_text(), "/compact");
    assert!(notice_text(&wired.app)
        .is_some_and(|text| text.starts_with("Slash commands cannot be queued")));
}

#[tokio::test]
async fn compact_is_refused_while_a_queue_edit_is_in_flight() {
    let mut wired = busy();
    wired.app.queue.items.push(QueueItem {
        replacing: true,
        ..queued("before", "before")
    });

    assert!(!wired.submit("/compact"));

    assert!(!vibe_rs::commands::compact_queue::is_queued(&wired.app));
    assert_eq!(wired.app.chat_input.full_text(), "/compact");
}

#[tokio::test]
async fn enter_steers_the_accepted_prompts_past_the_held_ones() {
    let mut wired = busy();
    wired.app.queue.items.push(queued("before", "before"));
    assert!(!wired.submit("/compact"));
    assert!(!wired.submit("after"));

    wired.press(KeyCode::Enter);

    let sent = wired.sent_methods().await;
    assert!(
        sent.contains(&"session/turn/queue/steer".to_owned()),
        "{sent:?}"
    );
    assert!(
        !sent.contains(&"session/turn/queue/replace".to_owned()),
        "{sent:?}"
    );
}

fn compacted_state(session_id: &str) -> PublicSessionState {
    serde_json::from_value(json!({"eventId": 5, "session": {"id": session_id}, "history": []}))
        .unwrap()
}

#[tokio::test]
async fn a_handoff_drops_the_old_queue_even_when_its_notification_lands_first() {
    let mut wired = Wired::ready();
    wired.app.queue.items.push(queued("old", "old"));
    wired
        .app
        .view
        .transcript
        .add(&json!({"entry": message("old", "user", "old")}));
    wired.notify(
        notification::SESSION_COMPACTED,
        json!({"sessionId": "new-session", "oldSessionId": "session",
            "state": {"eventId": 5, "session": {"id": "new-session"}, "history": []}}),
    );
    assert_eq!(wired.app.session.session_id.as_deref(), Some("new-session"));

    let state = compacted_state("new-session");
    compact::apply_manual_compacted(&mut wired.app, &wired.client, "session", state, "status");

    assert!(wired.app.queue.is_empty());
    assert!(!wired.app.view.transcript.contains("old"));
}

#[tokio::test]
async fn an_accepted_prompt_edited_during_a_compaction_is_not_sent_again() {
    let mut wired = Wired::ready();
    crate::support::compacting(&mut wired.app);
    wired.app.queue.items.push(QueueItem {
        sent: false,
        ..queued("edited", "edited")
    });

    let state = compacted_state("session");
    compact::apply_manual_compacted(&mut wired.app, &wired.client, "session", state, "status");

    assert_eq!(queued_texts(&wired.app), ["edited"]);
    let sent = wired.sent_methods().await;
    assert!(
        !sent.contains(&"workspace/prompt/prepare".to_owned()),
        "{sent:?}"
    );
    assert!(
        !sent.contains(&"session/turn/enqueue".to_owned()),
        "{sent:?}"
    );
}

#[tokio::test]
async fn an_interrupt_from_elsewhere_drops_the_queued_compact_with_a_notice() {
    let mut wired = held_behind_compact().await;

    turn_ended(&mut wired, "t-1", "interrupted");

    assert!(!vibe_rs::commands::compact_queue::is_queued(&wired.app));
    assert!(notice_text(&wired.app).is_some_and(|text| text.contains("the turn was interrupted")));
    assert!(compact_requests(&mut wired).await.is_empty());
}

#[tokio::test]
async fn a_direct_compact_does_not_hold_an_unacknowledged_prompt() {
    let mut wired = Wired::ready();
    crate::support::compacting(&mut wired.app);
    wired.app.queue.items.push(QueueItem {
        queue_item_id: None,
        sent: false,
        ever_sent: false,
        ..queued("unacked", "unacked")
    });

    assert!(!compact_queue::holds_prompts(&wired.app));
}

#[tokio::test]
async fn a_handoff_requeues_a_prompt_waiting_for_the_previous_enqueue_answer() {
    let mut wired = Wired::answering_only(&["workspace/prompt/prepare"]);
    wired.app.session.active_turn_id = Some("t-1".into());
    assert!(!wired.submit("sent"));
    // Typed before the enqueue answer for `sent`, so it waits unsent.
    assert!(!wired.submit("waiting"));
    let waiting = wired.app.queue.items[1].message_id.clone();
    assert_eq!(requests(&mut wired, "session/turn/enqueue").await.len(), 1);

    let state = compacted_state("new-session");
    compact::apply_manual_compacted(&mut wired.app, &wired.client, "session", state, "status");

    assert_eq!(queued_texts(&wired.app), ["waiting"]);
    assert!(!wired.app.view.transcript.contains(&waiting));
    let prepared = requests(&mut wired, "workspace/prompt/prepare").await;
    assert_eq!(prepared.len(), 1);
    assert_eq!(prepared[0]["params"]["sessionId"], "new-session");
}

/// A busy session with `first` awaiting its enqueue answer, `second` waiting behind it, then `/compact` queued.
async fn compact_typed_while_an_enqueue_waits() -> Wired {
    let mut wired = Wired::answering_only(&["workspace/prompt/prepare"]);
    wired.app.session.active_turn_id = Some("t-1".into());
    assert!(!wired.submit("first"));
    assert!(!wired.submit("second"));
    assert!(!wired.submit("/compact"));
    assert!(compact_queue::is_queued(&wired.app));
    wired.sent_frames().await;
    wired
}

#[tokio::test]
async fn a_prompt_typed_before_the_compact_is_sent_once_the_previous_enqueue_answers() {
    let mut wired = compact_typed_while_an_enqueue_waits().await;
    let first = wired.app.queue.items[0].message_id.clone();
    let second = wired.app.queue.items[1].message_id.clone();

    message_queue::apply_event(
        &mut wired.app,
        &wired.client,
        QueueEvent::Accepted {
            message_id: first,
            queue_item_id: "q-first".to_owned(),
            session_id: "session".to_owned(),
            images: Vec::new(),
            mentions: None,
        },
    );

    let enqueued = requests(&mut wired, "session/turn/enqueue").await;
    assert_eq!(enqueued.len(), 1);
    assert_eq!(
        enqueued[0]["params"]["entries"][0]["entryId"],
        second.as_str()
    );
}

#[tokio::test]
async fn ctrl_c_cancels_a_compact_typed_after_a_waiting_prompt() {
    let mut wired = compact_typed_while_an_enqueue_waits().await;

    wired.send_key(ctrl('c'));

    assert!(
        !compact_queue::is_queued(&wired.app),
        "the newest entry is the /compact"
    );
    assert_eq!(queued_texts(&wired.app), ["first", "second"]);
}
