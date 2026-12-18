//! Server-side edit hold lifecycle for queued prompts.

use std::time::Duration;

use serde_json::{json, Value};
use vibe_rs::message_queue::{self as mq, QueueItem};
use vibe_rs::ui_event::UiEvent;

use crate::common::entries::user;
use crate::support::wired::Wired;
use crate::support::{queued, queued_texts};

const QUEUED_ID: &str = "queued-1";
const QUEUE_ITEM_ID: &str = "q-1";

fn busy_with_queued() -> Wired {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("turn-1".into());
    wired.app.view.transcript.add(
        &user(QUEUED_ID, "original prompt")
            .completed()
            .local()
            .set("pending", true)
            .wrapped(),
    );
    wired.app.queue.items.push(QueueItem {
        queue_item_id: Some(QUEUE_ITEM_ID.into()),
        ..queued(QUEUED_ID, "original prompt")
    });
    wired
}

async fn next_request(wired: &mut Wired, method: &str) -> Value {
    loop {
        let frame = wired.next_frame().await;
        if frame["method"] == method {
            return frame;
        }
    }
}

async fn apply_next_queue_event(wired: &mut Wired) {
    let settled = tokio::time::timeout(Duration::from_secs(5), wired.events.recv()).await;
    let Ok(Some(UiEvent::Queue(event))) = settled else {
        panic!("expected a queue UI event");
    };
    mq::apply_event(&mut wired.app, &wired.client, event);
}

#[tokio::test]
async fn edit_selected_acquires_hold_and_save_sends_edit_save_with_matching_id() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);

    let start = next_request(&mut wired, "session/turn/queue/edit/start").await;
    assert_eq!(start["params"]["queueItemId"], QUEUE_ITEM_ID);
    let edit_id = start["params"]["editId"].as_str().unwrap().to_owned();
    assert!(uuid::Uuid::parse_str(&edit_id).is_ok());

    apply_next_queue_event(&mut wired).await;
    mq::save_edit(
        &mut wired.app,
        &wired.client,
        "edited prompt".to_owned().into(),
    );

    let save = next_request(&mut wired, "session/turn/queue/edit/save").await;
    assert_eq!(save["params"]["queueItemId"], QUEUE_ITEM_ID);
    assert_eq!(save["params"]["editId"], edit_id);
    assert_eq!(queued_texts(&wired.app), ["edited prompt"]);
}

#[tokio::test]
async fn end_edit_cancels_active_hold_with_matching_id() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);

    let start = next_request(&mut wired, "session/turn/queue/edit/start").await;
    let edit_id = start["params"]["editId"].as_str().unwrap().to_owned();
    apply_next_queue_event(&mut wired).await;

    mq::end_edit(&mut wired.app, &wired.client);

    let cancel = next_request(&mut wired, "session/turn/queue/edit/cancel").await;
    assert_eq!(cancel["params"]["queueItemId"], QUEUE_ITEM_ID);
    assert_eq!(cancel["params"]["editId"], edit_id);
    apply_next_queue_event(&mut wired).await;
    assert!(!mq::mutation_in_flight(&wired.app));
}

#[tokio::test]
async fn fast_save_waits_for_edit_start_before_sending_edit_save() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);

    mq::save_edit(&mut wired.app, &wired.client, "fast edit".to_owned().into());
    assert!(mq::mutation_in_flight(&wired.app));

    let start = next_request(&mut wired, "session/turn/queue/edit/start").await;
    let edit_id = start["params"]["editId"].as_str().unwrap().to_owned();
    apply_next_queue_event(&mut wired).await;

    let save = next_request(&mut wired, "session/turn/queue/edit/save").await;
    assert_eq!(save["params"]["editId"], edit_id);
    assert_eq!(queued_texts(&wired.app), ["fast edit"]);
}

#[tokio::test]
async fn fast_cancel_waits_for_edit_start_before_sending_edit_cancel() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);

    mq::end_edit(&mut wired.app, &wired.client);

    let start = next_request(&mut wired, "session/turn/queue/edit/start").await;
    let edit_id = start["params"]["editId"].as_str().unwrap().to_owned();
    apply_next_queue_event(&mut wired).await;

    let cancel = next_request(&mut wired, "session/turn/queue/edit/cancel").await;
    assert_eq!(cancel["params"]["editId"], edit_id);
    apply_next_queue_event(&mut wired).await;
    assert!(!mq::mutation_in_flight(&wired.app));
}

#[tokio::test]
async fn failed_edit_start_falls_back_to_queue_replace_on_save() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);

    let start = next_request(&mut wired, "session/turn/queue/edit/start").await;
    let edit_id = start["params"]["editId"].as_str().unwrap().to_owned();

    mq::save_edit(
        &mut wired.app,
        &wired.client,
        "fallback edit".to_owned().into(),
    );
    mq::apply_event(
        &mut wired.app,
        &wired.client,
        mq::QueueEvent::EditStarted {
            edit_id,
            accepted: false,
        },
    );

    let replace = next_request(&mut wired, "session/turn/queue/replace").await;
    assert_eq!(replace["params"]["queueItemId"], QUEUE_ITEM_ID);
    assert_eq!(
        replace["params"]["entries"][0]["content"][0],
        json!({"type": "text", "text": "fallback edit"})
    );
}

#[tokio::test]
async fn cancel_when_started_blocks_mutations_until_cancel_settles() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);
    mq::end_edit(&mut wired.app, &wired.client);

    assert!(mq::mutation_in_flight(&wired.app));
    assert!(!mq::can_steer(&wired.app));

    next_request(&mut wired, "session/turn/queue/edit/start").await;
    apply_next_queue_event(&mut wired).await;
    assert!(mq::mutation_in_flight(&wired.app));

    next_request(&mut wired, "session/turn/queue/edit/cancel").await;
    apply_next_queue_event(&mut wired).await;
    assert!(!mq::mutation_in_flight(&wired.app));
}

#[tokio::test]
async fn ctrl_c_twice_while_editing_interrupts_instead_of_dropping_held_item() {
    use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);
    next_request(&mut wired, "session/turn/queue/edit/start").await;
    apply_next_queue_event(&mut wired).await;

    let ctrl_c = KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL);
    wired.send_key(ctrl_c);
    assert!(wired.app.chat_input.full_text().is_empty());
    assert!(wired.app.queue.editing);
    assert!(!mq::has_removable(&wired.app));

    wired.send_key(ctrl_c);
    assert!(wired.app.queue.editing);
    assert_eq!(queued_texts(&wired.app), ["original prompt"]);
    next_request(&mut wired, "turn/interrupt").await;
}

#[tokio::test]
async fn abandon_while_start_in_flight_sends_abandon_immediately() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);
    let start = next_request(&mut wired, "session/turn/queue/edit/start").await;
    let edit_id = start["params"]["editId"].as_str().unwrap().to_owned();

    mq::abandon_edit_hold(&mut wired.app, &wired.client);
    wired.app.queue.clear();

    let abandon = next_request(&mut wired, "session/turn/queue/edit/abandon").await;
    assert_eq!(abandon["params"]["queueItemId"], QUEUE_ITEM_ID);
    assert_eq!(abandon["params"]["editId"], edit_id);
}

#[tokio::test]
async fn stale_edit_cancelled_does_not_flush_deferred_prompt() {
    let mut wired = busy_with_queued();
    wired.app.queue.items[0].replacing = true;
    assert!(mq::defer_prompt(
        &mut wired.app,
        "deferred".to_owned().into()
    ));

    mq::apply_event(
        &mut wired.app,
        &wired.client,
        mq::QueueEvent::EditCancelled {
            edit_id: "stale-edit-id".into(),
        },
    );

    assert_eq!(queued_texts(&wired.app), ["original prompt"]);
    assert!(wired.frames.try_recv().is_err());
}

#[tokio::test]
async fn accepted_other_group_still_folds_while_editing() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);
    next_request(&mut wired, "session/turn/queue/edit/start").await;
    apply_next_queue_event(&mut wired).await;

    wired.app.queue.items.push(QueueItem {
        message_id: "m2".into(),
        server_message_id: "m2".into(),
        queue_item_id: None,
        prompt: "second".to_owned().into(),
        mentions: None,
        sent: true,
        ever_sent: true,
        revision: 0,
        replacing: false,
        behind_compact: false,
    });
    wired.app.queue.items.push(QueueItem {
        message_id: "m3".into(),
        server_message_id: "m2".into(),
        queue_item_id: None,
        prompt: "third".to_owned().into(),
        mentions: None,
        sent: false,
        ever_sent: false,
        revision: 1,
        replacing: false,
        behind_compact: false,
    });

    mq::apply_event(
        &mut wired.app,
        &wired.client,
        mq::QueueEvent::Accepted {
            message_id: "m2".into(),
            queue_item_id: "qi-2".into(),
            session_id: "s-1".into(),
            images: Vec::new(),
            mentions: None,
        },
    );

    let replace = next_request(&mut wired, "session/turn/queue/replace").await;
    assert_eq!(replace["params"]["queueItemId"], "qi-2");
    assert_eq!(
        replace["params"]["entries"][0]["content"][0]["text"],
        "second\n\nthird"
    );
}

#[tokio::test]
async fn abandon_edit_hold_sends_abandon_for_active_hold() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);
    let start = next_request(&mut wired, "session/turn/queue/edit/start").await;
    let edit_id = start["params"]["editId"].as_str().unwrap().to_owned();
    apply_next_queue_event(&mut wired).await;

    mq::abandon_edit_hold(&mut wired.app, &wired.client);

    let abandon = next_request(&mut wired, "session/turn/queue/edit/abandon").await;
    assert_eq!(abandon["params"]["queueItemId"], QUEUE_ITEM_ID);
    assert_eq!(abandon["params"]["editId"], edit_id);
}

#[tokio::test]
async fn turn_started_flushes_prompt_deferred_during_blocking_edit_hold() {
    let mut wired = busy_with_queued();
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);
    mq::save_edit(&mut wired.app, &wired.client, "edited".to_owned().into());
    assert!(mq::mutation_in_flight(&wired.app));
    assert!(mq::defer_prompt(
        &mut wired.app,
        "follow-up".to_owned().into()
    ));

    assert!(mq::turn_started(
        &mut wired.app,
        &wired.client,
        QUEUE_ITEM_ID
    ));

    assert_eq!(queued_texts(&wired.app), ["edited", "follow-up"]);
    let enqueue = next_request(&mut wired, "session/turn/enqueue").await;
    assert_eq!(
        enqueue["params"]["entries"][0]["content"][0],
        json!({"type": "text", "text": "edited"})
    );
}
