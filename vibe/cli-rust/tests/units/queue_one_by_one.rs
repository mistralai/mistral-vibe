//! Each queued prompt is its own server queue item, enqueued in the order it was typed.

use serde_json::json;
use vibe_rs::message_queue::{self as mq, QueueEvent, QueueItem, ReplacementOutcome};

use crate::common::entries::user;
use crate::support::wired::Wired;
use crate::support::{queued, queued_texts};

fn enqueue_entry_ids(frames: &[serde_json::Value]) -> Vec<String> {
    frames
        .iter()
        .filter(|frame| frame["method"] == "session/turn/enqueue")
        .map(|frame| {
            frame["params"]["entries"][0]["entryId"]
                .as_str()
                .unwrap()
                .to_owned()
        })
        .collect()
}

#[tokio::test]
async fn a_prompt_waits_for_the_previous_enqueue_answer() {
    let mut wired = Wired::answering_only(&["workspace/prompt/prepare"]);
    assert!(!wired.submit("first"));
    assert!(!wired.submit("second"));

    let frames = wired.sent_frames().await;
    let first = wired.app.queue.items[0].message_id.clone();
    assert!(
        !wired.app.queue.items[1].ever_sent,
        "the second stays unsent until then"
    );
    assert_eq!(
        enqueue_entry_ids(&frames),
        [first],
        "the second waits for the first's answer"
    );
}

/// Remove the only prompt before its enqueue answer, optionally sync a queue that still lists it, then accept it.
async fn remove_before_the_answer(snapshot_first: bool) -> Wired {
    let mut wired = Wired::generating();
    assert!(!wired.submit("first"));
    let message_id = wired.app.queue.items[0].message_id.clone();
    assert!(mq::pop_last(&mut wired.app, &wired.client));
    assert!(wired.app.queue.is_empty());
    wired.sent_frames().await;

    if snapshot_first {
        let queue = json!({"paused": false, "items": [{"id": "q-first", "entries": [{
            "entryId": message_id, "role": "user",
            "content": [{"type": "text", "text": "first"}]}]}]});
        mq::sync(&mut wired.app, &wired.client, &queue);
        assert!(
            wired.app.queue.is_empty(),
            "the removed prompt is not restored"
        );
    }
    mq::apply_event(
        &mut wired.app,
        &wired.client,
        QueueEvent::Accepted {
            message_id,
            queue_item_id: "q-first".to_owned(),
            session_id: "session".to_owned(),
            images: Vec::new(),
            mentions: None,
        },
    );
    wired
}

async fn assert_removed_on_the_server(mut wired: Wired) {
    let frames = wired.sent_frames().await;
    let remove = frames
        .iter()
        .find(|frame| frame["method"] == "session/turn/queue/remove")
        .expect("the accepted item is removed");
    assert_eq!(remove["params"]["queueItemId"], "q-first");
    assert!(wired.app.queue.is_empty());
}

#[tokio::test]
async fn a_prompt_removed_before_its_enqueue_answer_is_removed_once_accepted() {
    assert_removed_on_the_server(remove_before_the_answer(false).await).await;
}

#[tokio::test]
async fn a_prompt_removed_before_its_enqueue_answer_is_not_restored_by_a_queue_update() {
    assert_removed_on_the_server(remove_before_the_answer(true).await).await;
}

#[tokio::test]
async fn a_removed_prompt_is_forgotten_once_a_queue_update_no_longer_lists_it() {
    let mut wired = Wired::generating();
    assert!(!wired.submit("first"));
    let message_id = wired.app.queue.items[0].message_id.clone();
    assert!(mq::pop_last(&mut wired.app, &wired.client));
    let listing = json!({"paused": false, "items": [{"id": "q-first", "entries": [{
        "entryId": message_id, "role": "user",
        "content": [{"type": "text", "text": "first"}]}]}]});
    mq::apply_event(
        &mut wired.app,
        &wired.client,
        QueueEvent::Accepted {
            message_id,
            queue_item_id: "q-first".to_owned(),
            session_id: "session".to_owned(),
            images: Vec::new(),
            mentions: None,
        },
    );

    mq::sync(&mut wired.app, &wired.client, &listing);
    assert!(
        wired.app.queue.is_empty(),
        "listed until its remove lands, it stays hidden"
    );
    mq::sync(
        &mut wired.app,
        &wired.client,
        &json!({"paused": false, "items": []}),
    );
    mq::sync(&mut wired.app, &wired.client, &listing);
    assert_eq!(
        queued_texts(&wired.app),
        ["first"],
        "once the server dropped it, the removal is forgotten"
    );
}

#[tokio::test]
async fn an_edit_promoted_before_its_replace_lands_stays_ahead_of_a_later_prompt() {
    let mut wired = Wired::generating();
    let entry = user("message-1", "original")
        .completed()
        .local()
        .set("pending", true);
    wired.app.view.transcript.add(&entry.wrapped());
    wired.app.queue.items.push(queued("message-1", "original"));
    wired.app.queue.selected = Some("message-1".to_owned());
    mq::replace_selected(&mut wired.app, &wired.client, "edited".to_owned());
    wired.app.queue.selected = None;

    assert!(
        !wired.submit("later"),
        "typed while the replace is in flight"
    );
    assert!(mq::turn_started(
        &mut wired.app,
        &wired.client,
        "q-message-1"
    ));
    let revision = wired.app.queue.items[0].revision;
    mq::apply_event(
        &mut wired.app,
        &wired.client,
        QueueEvent::GroupReplaced {
            server_message_id: "message-1".to_owned(),
            revision,
            covered: vec![(
                "message-1".to_owned(),
                "edited".to_owned(),
                Vec::new(),
                None,
            )],
            delivered: vec!["message-1".to_owned()],
            outcome: ReplacementOutcome::Consumed,
        },
    );

    assert_eq!(queued_texts(&wired.app), ["edited", "later"]);
}

#[tokio::test]
async fn steering_waits_only_for_the_oldest_prompt() {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("turn".into());
    wired.app.queue.items.push(queued("message-1", "first"));
    wired.app.queue.items.push(QueueItem {
        sent: false,
        replacing: true,
        ..queued("message-2", "second")
    });

    assert!(mq::steer_pending(&mut wired.app, &wired.client));

    let methods = wired.sent_methods().await;
    assert_eq!(methods, ["session/turn/queue/steer"]);
}

#[tokio::test]
async fn prompts_removed_while_waiting_never_reach_the_server() {
    let mut wired = Wired::answering_only(&["workspace/prompt/prepare"]);
    for index in 0..9 {
        assert!(!wired.submit(&format!("prompt {index}")));
    }
    let first = wired.app.queue.items[0].message_id.clone();
    while mq::pop_last(&mut wired.app, &wired.client) {}
    assert!(wired.app.queue.is_empty());
    wired.sent_frames().await;

    mq::apply_event(
        &mut wired.app,
        &wired.client,
        QueueEvent::Accepted {
            message_id: first,
            queue_item_id: "q-0".to_owned(),
            session_id: "session".to_owned(),
            images: Vec::new(),
            mentions: None,
        },
    );

    let methods = wired.sent_methods().await;
    assert_eq!(
        methods,
        ["session/turn/queue/remove"],
        "only the sent prompt is removed"
    );
}

#[tokio::test]
async fn removing_the_prompt_awaiting_its_answer_sends_the_next_one() {
    let mut wired = Wired::answering_only(&["workspace/prompt/prepare"]);
    assert!(!wired.submit("first"));
    assert!(!wired.submit("second"));
    wired.sent_frames().await;
    let second = wired.app.queue.items[1].message_id.clone();

    wired.app.queue.selected = Some(wired.app.queue.items[0].message_id.clone());
    mq::remove_selected(&mut wired.app, &wired.client);

    assert!(wired.app.queue.items[0].ever_sent);
    assert_eq!(enqueue_entry_ids(&wired.sent_frames().await), [second]);
}

/// Steer while both the oldest prompt `a` and the next one `b` have a replace in flight, then settle `a`'s.
async fn steer_waiting_for_the_head_replace(turn_after: &str) -> Vec<String> {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("turn".into());
    for (id, text) in [("a", "first"), ("b", "second")] {
        wired.app.queue.items.push(QueueItem {
            sent: false,
            replacing: true,
            ..queued(id, text)
        });
    }
    assert!(mq::steer_pending(&mut wired.app, &wired.client));
    wired.app.session.active_turn_id = Some(turn_after.into());

    mq::apply_event(
        &mut wired.app,
        &wired.client,
        QueueEvent::GroupReplaced {
            server_message_id: "a".to_owned(),
            revision: 0,
            covered: vec![("a".to_owned(), "first".to_owned(), Vec::new(), None)],
            delivered: Vec::new(),
            outcome: ReplacementOutcome::Replaced,
        },
    );
    wired.sent_methods().await
}

#[tokio::test]
async fn a_deferred_steer_runs_once_the_head_replace_settles() {
    let methods = steer_waiting_for_the_head_replace("turn").await;
    assert_eq!(
        methods,
        ["session/turn/queue/steer"],
        "it does not wait for `b`"
    );
}

#[tokio::test]
async fn a_deferred_steer_is_dropped_when_its_turn_ended() {
    let methods = steer_waiting_for_the_head_replace("next-turn").await;
    assert!(methods.is_empty(), "{methods:?}");
}

#[tokio::test]
async fn the_oldest_of_many_prompts_removed_before_their_answer_is_still_removed_once_accepted() {
    let mut wired = Wired::answering_only(&["workspace/prompt/prepare"]);
    wired.app.session.active_turn_id = Some("t-1".into());
    let mut removed = Vec::new();
    for index in 0..12 {
        assert!(!wired.submit(&format!("prompt {index}")));
        removed.push(wired.app.queue.items[0].message_id.clone());
        assert!(mq::pop_last(&mut wired.app, &wired.client));
    }
    wired.sent_frames().await;

    mq::apply_event(
        &mut wired.app,
        &wired.client,
        QueueEvent::Accepted {
            message_id: removed[0].clone(),
            queue_item_id: "q-0".to_owned(),
            session_id: "session".to_owned(),
            images: Vec::new(),
            mentions: None,
        },
    );

    assert_eq!(wired.sent_methods().await, ["session/turn/queue/remove"]);
}

#[tokio::test]
async fn a_removed_prompt_whose_enqueue_fails_shows_no_error() {
    let mut wired = Wired::generating();
    assert!(!wired.submit("first"));
    let message_id = wired.app.queue.items[0].message_id.clone();
    assert!(mq::pop_last(&mut wired.app, &wired.client));

    mq::apply_event(
        &mut wired.app,
        &wired.client,
        QueueEvent::Rejected {
            message_id: message_id.clone(),
            error: Some("prepare failed".to_owned()),
        },
    );

    assert!(!wired.app.view.transcript.contains(&message_id));
}
