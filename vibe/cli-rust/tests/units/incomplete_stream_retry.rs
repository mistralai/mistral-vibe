//! Silent incomplete-stream continuations: retry budget, queued-prompt guard, and the /retry offer.

use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::retry::MAX_INCOMPLETE_STREAM_RETRIES;
use vibe_rs::commands::CommandEvent;
use vibe_rs::event_handler::apply_notification;
use vibe_rs::message_queue::QueueItem;
use vibe_rs::server::{notification, Notification};

use crate::support::wired::Wired;
use crate::support::{messages, queued};

const RETRY_HINT: &str = "Run /retry [additional instructions] to try again.";

/// A running turn whose stream is about to end early.
fn harness() -> Wired {
    let mut harness = Wired::ready();
    start_turn(&mut harness.app);
    harness
}

fn start_turn(app: &mut App) {
    app.session.active_turn_id = Some("turn".into());
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
}

fn truncate_stream(harness: &mut Wired) {
    let event = Notification {
        method: notification::TURN_COMPLETED.into(),
        params: json!({"sessionId": "session", "turn": {
            "id": "turn", "sessionId": "session", "status": "failed",
            "error": {"code": "incomplete_stream", "message": "Stream ended early"},
        }}),
    };
    apply_notification(&mut harness.app, &harness.client, &event);
}

fn error_rows(app: &App) -> Vec<String> {
    messages(app)
        .into_iter()
        .filter(|(role, _)| role == "command_error")
        .map(|(_, text)| text)
        .collect()
}

#[tokio::test]
async fn two_silent_continuations_then_the_third_truncation_offers_retry_once() {
    let mut harness = harness();
    for attempt in 1..=MAX_INCOMPLETE_STREAM_RETRIES {
        truncate_stream(&mut harness);
        assert_eq!(harness.next_method().await, "turn/start");
        let Some(CommandEvent::Operation { operation, reply }) = harness.commands.recv().await
        else {
            panic!("the turn/start answer lands");
        };
        vibe_rs::commands::reply::apply(&mut harness.app, &harness.client, operation, reply);
        assert_eq!(harness.app.session.incomplete_stream_retries, attempt);
        assert!(error_rows(&harness.app).is_empty());
        assert!(matches!(
            harness.app.session.status,
            Status::Generating { .. }
        ));
        // The continuation's own turn starts, ending its operation.
        harness.notify(
            notification::TURN_STARTED,
            json!({"sessionId": "session", "turn": {"id": "turn"}}),
        );
    }

    truncate_stream(&mut harness);
    assert_eq!(
        harness.app.session.incomplete_stream_retries, MAX_INCOMPLETE_STREAM_RETRIES,
        "no third continuation"
    );
    let errors = error_rows(&harness.app);
    assert_eq!(errors.len(), 1);
    assert!(errors[0].contains("Stream ended early"));
    assert!(errors[0].contains(RETRY_HINT));
    assert!(harness.app.session.can_retry);
    assert!(matches!(harness.app.session.status, Status::Ready));
}

#[tokio::test]
async fn a_queued_prompt_is_not_overtaken_by_a_silent_continuation() {
    let mut harness = harness();
    harness.app.queue.items.push(QueueItem {
        queue_item_id: Some("queued-1".into()),
        ..queued("queued-row", "t2")
    });

    truncate_stream(&mut harness);
    assert_eq!(
        harness.app.session.incomplete_stream_retries, 0,
        "no continuation turn/start"
    );
    let errors = error_rows(&harness.app);
    assert_eq!(errors.len(), 1);
    assert!(errors[0].contains(RETRY_HINT));
    assert!(harness.app.session.can_retry);
    assert_eq!(
        harness.app.queue.items.len(),
        1,
        "the queued prompt stays next"
    );
}
