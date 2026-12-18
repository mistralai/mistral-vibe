//! An interrupt before any answer takes the prompt back: the turn is rewound and the prompt refills the input.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::rewind;
use vibe_rs::server::notification;

use crate::common::entries::{msg, reasoning};
use crate::support::notify;
use crate::support::wired::Wired;

fn text(id: &str, role: &str, text: &str) -> Value {
    msg(id, role, text).turn("turn").wrapped()
}

fn earlier(id: &str, role: &str, body: &str) -> Value {
    msg(id, role, body).turn("turn-0").wrapped()
}

fn bash_effect() -> Value {
    json!({"entry": {"id": "t1", "type": "effect", "title": "bash"}})
}

/// A session generating the turn of `world` (u1), after an answered `hello` (u0).
fn harness() -> Wired {
    let mut h = Wired::generating();
    h.app.session.active_turn_id = Some("turn".to_owned());
    h.app.view.transcript.add(&earlier("u0", "user", "hello"));
    h.app
        .view
        .transcript
        .add(&earlier("a0", "assistant", "Hi."));
    h.app.view.transcript.add(&text("u1", "user", "world"));
    h
}

fn settle(h: &mut Wired, status: &str) {
    rewind::turn_settled(&mut h.app, &h.client, Some("turn"), Some(status));
}

fn has_interrupt_marker(h: &Wired) -> bool {
    h.app
        .view
        .transcript
        .lines()
        .any(|line| matches!(line.entry, vibe_rs::server::HistoryEntry::Interrupt(_)))
}

#[tokio::test]
async fn only_assistant_text_or_a_tool_call_answers_a_prompt() {
    let mut h = harness();
    assert_eq!(
        h.app.view.transcript.unanswered_prompt().as_deref(),
        Some("u1")
    );
    h.app
        .view
        .transcript
        .add(&reasoning("r1", "thinking").wrapped());
    h.app.view.transcript.add(&text("e1", "assistant", "  "));
    assert_eq!(
        h.app.view.transcript.unanswered_prompt().as_deref(),
        Some("u1")
    );
    h.app.view.transcript.add(&bash_effect());
    assert_eq!(h.app.view.transcript.unanswered_prompt(), None);
}

#[tokio::test]
async fn an_interrupt_before_any_answer_rewinds_the_turn_once_it_completes() {
    let mut h = harness();
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    assert!(h.app.session.taking_back);
    assert!(!has_interrupt_marker(&h));
    settle(&mut h, "interrupted");
    let frame = h.next_frame().await;
    assert_eq!(frame["method"], "session/rewind");
    assert_eq!(frame["params"]["entryId"], "u1");
    assert_eq!(frame["params"]["inplace"], true);
    assert_eq!(frame["params"]["restoreFiles"], false);
    assert!(!h.app.rewind.open);
    assert_eq!(h.app.rewind.entry_id, None);
}

#[tokio::test]
async fn a_second_escape_does_not_open_the_panel_during_a_take_back() {
    let mut h = harness();
    h.press(KeyCode::Esc);
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    assert!(h.frames.try_recv().is_err());
    assert!(!h.app.rewind.open);
}

#[tokio::test]
async fn an_interrupt_after_an_answer_leaves_the_marker() {
    let mut h = harness();
    h.app.view.transcript.add(&text("a1", "assistant", "Wor"));
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    assert!(!h.app.session.taking_back);
    assert!(has_interrupt_marker(&h));
}

#[tokio::test]
async fn an_interrupt_with_a_draft_leaves_the_marker() {
    let mut h = harness();
    h.app.chat_input.load_prompt_text("next idea".to_owned());
    h.press(KeyCode::Esc);
    assert!(!h.app.session.taking_back);
    assert!(has_interrupt_marker(&h));
}

#[tokio::test]
async fn an_answer_landing_before_completion_falls_back_to_the_marker() {
    let mut h = harness();
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    h.app.view.transcript.add(&bash_effect());
    settle(&mut h, "interrupted");
    assert!(!h.app.session.taking_back);
    assert!(has_interrupt_marker(&h));
    assert!(h.frames.try_recv().is_err());
}

#[tokio::test]
async fn a_turn_that_ends_otherwise_than_interrupted_keeps_its_prompt() {
    let mut h = harness();
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    settle(&mut h, "failed");
    assert!(!h.app.session.taking_back);
    assert!(has_interrupt_marker(&h));
    assert!(h.frames.try_recv().is_err());
}

#[tokio::test]
async fn a_steered_turn_with_two_prompts_is_not_taken_back() {
    let mut h = harness();
    h.app.view.transcript.add(&text("u2", "user", "and also"));
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    settle(&mut h, "interrupted");
    assert!(has_interrupt_marker(&h));
    assert!(h.frames.try_recv().is_err());
}

#[tokio::test]
async fn the_input_waits_while_the_take_back_rewinds() {
    let mut h = harness();
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    settle(&mut h, "interrupted");
    assert_eq!(h.next_method().await, "session/rewind");
    h.app.chat_input.load_prompt_text("too early".to_owned());
    h.press(KeyCode::Enter);
    assert_eq!(h.app.chat_input.full_text(), "too early");
    assert!(h.app.overlays.notice.is_some());
    assert!(h.frames.try_recv().is_err());
}

#[tokio::test]
async fn a_failed_take_back_restores_the_marker_and_the_retry_offer() {
    let mut h = harness();
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    rewind::apply_event(&mut h.app, &h.client, rewind::Event::Failed("busy".into()));
    assert!(!h.app.session.taking_back);
    assert!(has_interrupt_marker(&h));
    assert!(h.app.session.can_retry);
}

#[tokio::test]
async fn the_input_still_submits_before_the_interrupted_turn_completes() {
    let mut h = harness();
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    h.app.chat_input.load_prompt_text("next idea".to_owned());
    h.press(KeyCode::Enter);
    assert!(h.app.chat_input.full_text().is_empty());
}

#[tokio::test]
async fn another_turn_starting_first_restores_the_marker() {
    let mut h = harness();
    h.press(KeyCode::Esc);
    assert_eq!(h.next_method().await, "turn/interrupt");
    notify(
        &mut h.app,
        notification::TURN_STARTED,
        json!({"turn": {"id": "loop-turn"}}),
    );
    assert!(!h.app.session.taking_back);
    assert!(has_interrupt_marker(&h));
}
