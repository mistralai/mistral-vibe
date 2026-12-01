//! `/retry` replaces the rows a failed or interrupted turn left with the retried reply.

use serde_json::{json, Value};
use vibe_rs::app::Status;
use vibe_rs::commands::{retry, submission};
use vibe_rs::server::{notification, PublicSessionState};

use crate::support::wired::{generating, Wired};
use crate::support::{message, messages};

const SESSION: &str = "session";
const TURN: &str = "turn-1";

fn add(harness: &mut Wired, entry: Value) {
    harness.notify(
        notification::HISTORY_ENTRY_ADDED,
        json!({"sessionId": SESSION, "entry": entry}),
    );
}

fn start_turn(harness: &mut Wired, id: &str) {
    harness.notify(
        notification::TURN_STARTED,
        json!({"sessionId": SESSION, "turn": {"id": id, "status": "in_progress"}}),
    );
}

fn end_turn(harness: &mut Wired, id: &str, status: &str) {
    let mut turn = json!({"id": id, "status": status});
    if status == "failed" {
        turn["error"] = json!({"code": "backend_error", "message": "Upstream 502"});
    }
    harness.notify(
        notification::TURN_COMPLETED,
        json!({"sessionId": SESSION, "turn": turn}),
    );
}

/// The user submitted `hello`; the server started the turn and streamed part of an answer.
fn streaming_turn(harness: &mut Wired) {
    harness.app.set_status(generating());
    start_turn(harness, TURN);
    add(harness, in_turn(message("user", "user", "hello")));
    add(harness, in_turn(message("partial", "assistant", "Hi the")));
}

/// The server settles the cut-off answer as discarded, as it does before ending the turn.
fn discard_partial(harness: &mut Wired, cause: &str) {
    harness.notify(
        notification::HISTORY_ENTRY_UPDATED,
        json!({"sessionId": SESSION, "turnId": TURN, "entryId": "partial", "patch": [
            {"op": "add", "path": "/outcome", "value": {"type": "discarded", "cause": cause}},
        ]}),
    );
}

fn escape(harness: &mut Wired) {
    submission::interrupt_turn(&mut harness.app, &harness.client);
}

/// `/retry`, then the retried turn's first entry.
fn retry_and_reply(harness: &mut Wired, reply: &str) {
    retry::start_retry(&mut harness.app, &harness.client, "");
    start_turn(harness, "turn-2");
    add(harness, message("reply", "assistant", reply));
}

fn shown(harness: &Wired) -> Vec<String> {
    messages(&harness.app)
        .into_iter()
        .map(|(_, text)| text)
        .collect()
}

fn interrupt_markers(harness: &Wired) -> usize {
    harness
        .app
        .view
        .transcript
        .lines()
        .filter(|line| matches!(line.entry, vibe_rs::server::HistoryEntry::Interrupt(_)))
        .count()
}

fn in_turn(mut entry: Value) -> Value {
    entry["turnId"] = json!(TURN);
    entry
}

#[tokio::test]
async fn a_failure_is_replaced_by_the_retried_reply() {
    let mut harness = Wired::ready();
    streaming_turn(&mut harness);
    discard_partial(&mut harness, "failure");
    end_turn(&mut harness, TURN, "failed");
    assert!(harness.app.session.can_retry);

    retry_and_reply(&mut harness, "Hi there.");

    assert_eq!(shown(&harness), ["hello", "Hi there."]);
    assert!(harness.app.session.retry_presentation.is_none());
}

#[tokio::test]
async fn esc_mid_answer_is_replaced_by_the_retried_reply() {
    let mut harness = Wired::ready();
    streaming_turn(&mut harness);
    escape(&mut harness);
    assert!(
        !harness.app.session.can_retry,
        "nothing to retry before the turn ends"
    );
    discard_partial(&mut harness, "interrupt");
    end_turn(&mut harness, TURN, "interrupted");

    retry_and_reply(&mut harness, "Hi there.");

    assert_eq!(shown(&harness), ["hello", "Hi there."]);
    assert_eq!(interrupt_markers(&harness), 0);
}

#[tokio::test]
async fn esc_before_the_turn_starts_takes_the_prompt_back_instead_of_offering_a_retry() {
    let mut harness = Wired::ready();
    harness.app.set_status(generating());
    escape(&mut harness);
    start_turn(&mut harness, TURN);
    add(&mut harness, in_turn(message("user", "user", "hello")));
    end_turn(&mut harness, TURN, "interrupted");

    assert!(!harness.app.session.can_retry);
    assert_eq!(interrupt_markers(&harness), 0);
}

#[tokio::test]
async fn an_offer_waits_for_the_user_to_retry() {
    let mut harness = Wired::ready();
    streaming_turn(&mut harness);
    discard_partial(&mut harness, "failure");
    end_turn(&mut harness, TURN, "failed");

    add(&mut harness, message("late", "assistant", "Late."));

    assert!(harness.app.session.can_retry);
    assert!(shown(&harness).contains(&"Hi the".to_owned()));
}

#[tokio::test]
async fn a_new_prompt_cancels_the_offer_and_keeps_the_rows() {
    let mut harness = Wired::ready();
    streaming_turn(&mut harness);
    discard_partial(&mut harness, "failure");
    end_turn(&mut harness, TURN, "failed");

    add(&mut harness, message("next", "user", "next"));

    assert!(!harness.app.session.can_retry);
    assert!(harness.app.session.retry_presentation.is_none());
    assert_eq!(shown(&harness)[..2], ["hello", "Hi the"]);
}

#[tokio::test]
async fn esc_on_a_new_prompt_drops_the_earlier_offer() {
    let mut harness = Wired::ready();
    streaming_turn(&mut harness);
    discard_partial(&mut harness, "failure");
    end_turn(&mut harness, TURN, "failed");
    harness.app.set_status(generating());

    escape(&mut harness);
    start_turn(&mut harness, "turn-2");
    add(&mut harness, message("next", "user", "next"));
    end_turn(&mut harness, "turn-2", "interrupted");
    retry_and_reply(&mut harness, "Done.");

    assert_eq!(interrupt_markers(&harness), 0);
    assert!(
        shown(&harness).contains(&"Hi the".to_owned()),
        "the earlier turn's rows stay"
    );
}

#[tokio::test]
async fn a_rejected_interrupted_prompt_keeps_its_marker_out_of_the_next_retry() {
    let mut harness = Wired::ready();
    harness.app.queue.items = vec![crate::support::queued("a", "first")];
    harness.app.set_status(generating());
    escape(&mut harness);
    let rejected = vibe_rs::message_queue::QueueEvent::Rejected {
        message_id: "a".into(),
        error: None,
    };
    vibe_rs::message_queue::apply_event(&mut harness.app, &harness.client, rejected);

    streaming_turn(&mut harness);
    discard_partial(&mut harness, "failure");
    end_turn(&mut harness, TURN, "failed");
    retry_and_reply(&mut harness, "Hi there.");

    assert_eq!(
        interrupt_markers(&harness),
        1,
        "the rejected prompt's marker stays"
    );
}

#[tokio::test]
async fn a_rejected_queued_prompt_keeps_the_running_turns_marker_tracked() {
    let mut harness = Wired::ready();
    streaming_turn(&mut harness);
    harness.app.queue.items = vec![crate::support::queued("b", "second")];
    escape(&mut harness);
    let rejected = vibe_rs::message_queue::QueueEvent::Rejected {
        message_id: "b".into(),
        error: None,
    };
    vibe_rs::message_queue::apply_event(&mut harness.app, &harness.client, rejected);

    discard_partial(&mut harness, "interrupt");
    end_turn(&mut harness, TURN, "interrupted");
    retry_and_reply(&mut harness, "Hi there.");

    assert_eq!(shown(&harness), ["hello", "Hi there."]);
    assert_eq!(interrupt_markers(&harness), 0);
}

#[tokio::test]
async fn a_second_failure_keeps_the_first_rows_and_adds_its_error() {
    let mut harness = Wired::ready();
    streaming_turn(&mut harness);
    discard_partial(&mut harness, "failure");
    end_turn(&mut harness, TURN, "failed");
    retry::start_retry(&mut harness.app, &harness.client, "");
    start_turn(&mut harness, "turn-2");
    end_turn(&mut harness, "turn-2", "failed");
    assert!(harness.app.session.can_retry);

    retry_and_reply(&mut harness, "Hi there.");

    assert_eq!(shown(&harness), ["hello", "Hi there."]);
}

#[tokio::test]
async fn retry_with_nothing_to_retry_warns_and_sends_nothing() {
    let mut harness = Wired::ready();

    retry::start_retry(&mut harness.app, &harness.client, "");

    assert_eq!(
        messages(&harness.app),
        [(
            "command_warning".to_owned(),
            retry::NOTHING_TO_RETRY.to_owned()
        )]
    );
    assert!(matches!(harness.app.session.status, Status::Ready));
}

#[tokio::test]
async fn a_replaced_row_stays_hidden_across_a_live_snapshot() {
    let mut harness = Wired::ready();
    streaming_turn(&mut harness);
    discard_partial(&mut harness, "failure");
    end_turn(&mut harness, TURN, "failed");
    retry_and_reply(&mut harness, "Hi there.");

    let state: PublicSessionState = serde_json::from_value(json!({
        "eventId": 99,
        "session": {"id": SESSION},
        "history": [
            in_turn(message("user", "user", "hello")),
            harness.app.view.transcript.entry_raw("partial").cloned().unwrap(),
            message("reply", "assistant", "Hi there."),
        ],
    }))
    .unwrap();
    harness.app.view.transcript.load_live_snapshot(&state);

    assert_eq!(shown(&harness), ["hello", "Hi there."]);
}

#[tokio::test]
async fn a_session_switch_drops_the_offer() {
    let mut harness = Wired::ready();
    streaming_turn(&mut harness);
    discard_partial(&mut harness, "failure");
    end_turn(&mut harness, TURN, "failed");

    harness.app.set_session_id("s2".into());

    assert!(harness.app.session.retry_presentation.is_none());
    assert!(!harness.app.session.can_retry);
}
