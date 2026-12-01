//! The interrupt marker suggests `/retry` only while the retry offer covers it.

use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::{retry, submission};
use vibe_rs::server::{notification, HistoryEntry};

use crate::support::message;
use crate::support::wired::Wired;

const SESSION: &str = "s1";
const TURN: &str = "turn-1";

/// A turn the user interrupted with Esc, which the server then ended.
fn interrupted() -> Wired {
    let mut harness = Wired::ready();
    harness.app.session.session_id = Some(SESSION.into());
    interrupt(&mut harness, TURN);
    harness
}

/// The turn `id` starts, Esc interrupts it, and the server ends it.
fn interrupt(harness: &mut Wired, id: &str) {
    harness.app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    harness.notify(
        notification::TURN_STARTED,
        json!({"sessionId": SESSION, "turn": {"id": id, "status": "in_progress"}}),
    );
    submission::interrupt_turn(&mut harness.app, &harness.client);
    harness.notify(
        notification::TURN_COMPLETED,
        json!({"sessionId": SESSION, "turn": {"id": id, "status": "interrupted"}}),
    );
}

fn marker_hints(app: &App) -> Vec<bool> {
    app.view
        .transcript
        .lines()
        .filter_map(|line| match line.entry {
            HistoryEntry::Interrupt(marker) => Some(marker.retryable),
            _ => None,
        })
        .collect()
}

#[tokio::test]
async fn an_interrupted_turn_offers_retry_on_its_marker() {
    let harness = interrupted();

    assert_eq!(marker_hints(&harness.app), [true]);
}

#[tokio::test]
async fn a_new_prompt_takes_the_retry_hint_off_the_marker() {
    let mut harness = interrupted();

    harness.notify(
        notification::HISTORY_ENTRY_ADDED,
        json!({"sessionId": SESSION, "entry": message("next", "user", "next")}),
    );

    assert_eq!(marker_hints(&harness.app), [false]);
}

#[tokio::test]
async fn sending_retry_takes_the_hint_off_until_the_retry_fails() {
    let mut harness = interrupted();

    retry::start_retry(&mut harness.app, &harness.client, "");
    let sent = marker_hints(&harness.app);
    // A retry whose turn/start fails re-offers /retry on the same rows.
    retry::offer(&mut harness.app, None, None);

    assert_eq!(sent, [false]);
    assert_eq!(marker_hints(&harness.app), [true]);
}

#[tokio::test]
async fn a_second_interrupt_moves_the_hint_to_its_own_marker() {
    let mut harness = interrupted();

    interrupt(&mut harness, "turn-2");

    assert_eq!(marker_hints(&harness.app), [false, true]);
}

#[tokio::test]
async fn interrupting_a_retry_before_it_answers_offers_retry_on_the_new_marker_only() {
    let mut harness = interrupted();
    retry::start_retry(&mut harness.app, &harness.client, "");

    interrupt(&mut harness, "turn-2");

    assert_eq!(marker_hints(&harness.app), [false, true]);
}
