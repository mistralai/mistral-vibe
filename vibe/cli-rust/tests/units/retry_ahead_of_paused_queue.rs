//! A `/retry` running ahead of a paused queue leaves it to the user: Enter and new prompts still release it.

use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::reply::{self, Reply};
use vibe_rs::commands::submission;
use vibe_rs::message_queue::Cancel;
use vibe_rs::server::notification;

use crate::common::entries::user;
use crate::support::wired::Wired;
use crate::support::{queued, redraw, rows};

const HELD_ID: &str = "held";
const RESUME: &str = "session/turn/queue/resume";

/// An idle session whose last turn was interrupted, with a prompt held in the paused queue.
fn paused_session() -> Wired {
    let mut wired = Wired::ready();
    let app = &mut wired.app;
    app.session.can_retry = true;
    app.view.transcript.add(
        &user(HELD_ID, "held prompt")
            .completed()
            .local()
            .set("pending", true)
            .wrapped(),
    );
    wired.app.queue.items.push(queued(HELD_ID, "held prompt"));
    wired.app.queue.paused = true;
    wired
}

fn header(app: &mut App) -> String {
    rows(&redraw(app))
        .into_iter()
        .find(|row| row.contains("» Queued"))
        .expect("the queue header is drawn")
}

/// The paused session with `/retry` sent and its frames drained.
async fn retrying() -> Wired {
    let mut wired = paused_session();
    assert!(!wired.submit("/retry"));
    let sent = wired.sent_methods().await;
    assert!(sent.contains(&"turn/start".to_owned()));
    assert!(
        !sent.contains(&RESUME.to_owned()),
        "the retry alone keeps it held"
    );
    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));
    wired
}

#[tokio::test]
async fn an_empty_enter_during_the_retry_releases_the_queue() {
    let mut wired = retrying().await;

    assert!(header(&mut wired.app).contains("Enter to send · ↑ to edit"));
    assert!(!wired.submit(""));

    assert!(wired.sent_methods().await.contains(&RESUME.to_owned()));
    assert!(!wired.app.queue.paused);
}

#[tokio::test]
async fn a_prompt_typed_during_the_retry_releases_the_queue() {
    let mut wired = retrying().await;

    assert!(!wired.submit("follow-up"));

    assert!(wired.sent_methods().await.contains(&RESUME.to_owned()));
    assert_eq!(wired.app.queue.len(), 2);
    assert!(!wired.app.queue.paused);
}

fn turn_started(wired: &mut Wired, turn_id: &str) {
    wired.notify(
        notification::TURN_STARTED,
        json!({"sessionId": "session", "turn": {"id": turn_id}}),
    );
}

fn answer(wired: &mut Wired, answer: Reply) {
    let operation = wired.app.operation.clone().expect("the retry is in flight");
    reply::apply(&mut wired.app, &wired.client, operation, answer);
}

#[tokio::test]
async fn esc_between_the_retry_answer_and_its_start_interrupts_the_retry() {
    let mut wired = retrying().await;
    let turn_id = Some("t-retry".to_owned());
    answer(&mut wired, Reply::RetryStarted { turn_id });
    assert!(
        wired.app.operation.is_some(),
        "the retry lasts until its turn starts"
    );

    submission::interrupt_turn(&mut wired.app, &wired.client);
    assert_eq!(wired.app.queue.cancelled, Some(Cancel::Unqueued));

    turn_started(&mut wired, "t-retry");
    assert!(wired.app.operation.is_none());
    assert!(wired
        .sent_methods()
        .await
        .contains(&"turn/interrupt".to_owned()));
}

#[tokio::test]
async fn another_turn_starting_after_the_retry_answer_keeps_the_retry_in_flight() {
    let mut wired = retrying().await;
    let turn_id = Some("t-retry".to_owned());
    answer(&mut wired, Reply::RetryStarted { turn_id });

    turn_started(&mut wired, "t-loop");

    assert!(wired.app.operation.is_some());
}

#[tokio::test]
async fn a_retry_failure_after_another_turn_started_still_shows_and_offers_retry() {
    let mut wired = retrying().await;
    let operation = wired.app.operation.clone().expect("the retry is in flight");
    turn_started(&mut wired, "t-loop");
    assert!(wired.app.operation.is_none());

    let error = "refused".to_owned();
    reply::apply(
        &mut wired.app,
        &wired.client,
        operation,
        Reply::RetryFailed { error },
    );

    assert!(wired.app.session.can_retry);
    let text = rows(&redraw(&mut wired.app)).join("\n");
    assert!(text.contains("refused"), "{text}");
}

#[tokio::test]
async fn a_stale_retry_failure_leaves_newer_work_alone() {
    let mut wired = retrying().await;
    let stale = wired.app.operation.clone().expect("the retry is in flight");
    turn_started(&mut wired, "t-loop");
    let newer = vibe_rs::operation::begin(&mut wired.app, vibe_rs::operation::Kind::Clear);
    wired.app.queue.cancelled = Some(Cancel::Unqueued);

    let error = "refused".to_owned();
    reply::apply(
        &mut wired.app,
        &wired.client,
        stale,
        Reply::RetryFailed { error },
    );

    assert_eq!(wired.app.operation, newer);
    assert_eq!(wired.app.queue.cancelled, Some(Cancel::Unqueued));
    let text = rows(&redraw(&mut wired.app)).join("\n");
    assert!(!text.contains("refused"), "{text}");
}

#[tokio::test]
async fn esc_on_a_named_retry_spares_another_turn_and_waits_for_the_retry() {
    let mut wired = retrying().await;
    let turn_id = Some("t-retry".to_owned());
    answer(&mut wired, Reply::RetryStarted { turn_id });
    submission::interrupt_turn(&mut wired.app, &wired.client);

    turn_started(&mut wired, "t-loop");
    assert_eq!(wired.app.queue.cancelled, Some(Cancel::Unqueued));
    assert!(!wired
        .sent_methods()
        .await
        .contains(&"turn/interrupt".to_owned()));

    turn_started(&mut wired, "t-retry");
    assert!(wired
        .sent_methods()
        .await
        .contains(&"turn/interrupt".to_owned()));
}

#[tokio::test]
async fn before_its_answer_any_unqueued_turn_is_taken_for_the_retry() {
    let mut wired = retrying().await;

    turn_started(&mut wired, "t-loop");

    assert!(
        wired.app.operation.is_none(),
        "the answer may land after its own turn"
    );
}

#[tokio::test]
async fn an_answer_naming_a_turn_whose_rows_are_shown_ends_the_retry() {
    let mut wired = retrying().await;
    let mut entry = crate::support::message("r1", "assistant", "done");
    entry["turnId"] = json!("t-retry");
    wired.notify(
        notification::HISTORY_ENTRY_ADDED,
        json!({"sessionId": "session", "entry": entry}),
    );
    assert!(wired.app.operation.is_some());

    let turn_id = Some("t-retry".to_owned());
    answer(&mut wired, Reply::RetryStarted { turn_id });

    assert!(wired.app.operation.is_none());
}

#[tokio::test]
async fn a_late_retry_failure_keeps_a_queued_prompts_interrupt() {
    let mut wired = retrying().await;
    let stale = wired.app.operation.clone().expect("the retry is in flight");
    turn_started(&mut wired, "t-loop");
    wired.app.queue.cancelled = Some(Cancel::Prompt("q-held".into()));

    let error = "refused".to_owned();
    reply::apply(
        &mut wired.app,
        &wired.client,
        stale,
        Reply::RetryFailed { error },
    );

    assert_eq!(
        wired.app.queue.cancelled,
        Some(Cancel::Prompt("q-held".into()))
    );
}

#[tokio::test]
async fn a_named_retry_ending_without_a_start_drops_its_interrupt() {
    let mut wired = retrying().await;
    let turn_id = Some("t-retry".to_owned());
    answer(&mut wired, Reply::RetryStarted { turn_id });
    submission::interrupt_turn(&mut wired.app, &wired.client);
    assert_eq!(wired.app.queue.cancelled, Some(Cancel::Unqueued));

    let turn = json!({"id": "t-retry", "status": "failed"});
    wired.notify(
        notification::TURN_COMPLETED,
        json!({"sessionId": "session", "turn": turn}),
    );

    assert!(wired.app.operation.is_none());
    assert_eq!(wired.app.queue.cancelled, None);
}
