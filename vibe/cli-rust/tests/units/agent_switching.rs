//! Shift+Tab approval policy switches: submit guard, delayed prompt spinner, failure recovery and chasing.

use std::sync::Arc;
use std::time::Duration;

use crossterm::event::KeyCode;
use ratatui::layout::Rect;
use serde_json::{json, Value};
use vibe_rs::agents::{self, Event};
use vibe_rs::app::{App, Severity, Status};
use vibe_rs::server::Client;
use vibe_rs::ui_event::{self, UiEvent};

use crate::feedback_support::{errors, notice};
use crate::support::wired::Wired;
use crate::support::{render, row};

const POLICIES: [&str; 3] = ["default", "plan", "accept-edits"];

fn runtime(active: &str) -> Value {
    let policies: Vec<Value> = POLICIES
        .iter()
        .map(|name| json!({"name": name, "displayName": name}))
        .collect();
    json!({"runtime": {
        "activeApprovalPolicy": {"name": active, "displayName": active},
        "approvalPolicies": policies,
    }})
}

/// A ready session on `default`; `answering` picks a server that accepts switches.
fn harness(answering: bool) -> Wired {
    let mut harness = if answering {
        Wired::ready()
    } else {
        Wired::refusing()
    };
    agents::apply_runtime(&mut harness.app, &runtime("default"));
    harness
}

/// The policy the next `session/approvalPolicy/update` frame on the wire asks for.
async fn requested_policy(harness: &mut Wired) -> String {
    let frame = harness.next_frame().await;
    assert_eq!(frame["method"], "session/approvalPolicy/update");
    assert_eq!(frame["params"]["sessionId"], "session");
    frame["params"]["approvalPolicy"]
        .as_str()
        .unwrap()
        .to_owned()
}

/// The oldest switch answer in flight.
async fn next_event(harness: &mut Wired) -> Event {
    let event = tokio::time::timeout(Duration::from_secs(5), harness.events.recv()).await;
    let Ok(Some(UiEvent::Agents(event))) = event else {
        panic!("the switch settles");
    };
    event
}

/// Settle the oldest switch in flight; a successful one lands on its target.
async fn settle(harness: &mut Wired) -> String {
    let mut event = next_event(harness).await;
    if event.runtime.is_ok() {
        event.runtime = Ok(runtime(&event.target));
    }
    let target = event.target.clone();
    ui_event::apply(&mut harness.app, &harness.client, event.into());
    target
}

/// The composer's first content row, which starts with the prompt marker.
fn prompt_row(app: &mut App) -> String {
    let width = 40;
    let buffer = render(width, 4, |frame| {
        vibe_rs::ui::chat_input::draw(app, frame, Rect::new(0, 0, width, 4));
    });
    row(&buffer, 1)
}

#[tokio::test]
async fn enter_is_swallowed_while_a_switch_is_in_flight_and_submits_once_it_settles() {
    let mut harness = harness(true);
    harness.type_text("hello while switching");
    harness.press(KeyCode::BackTab);
    assert_eq!(requested_policy(&mut harness).await, "plan");
    assert!(agents::switching(&harness.app));
    // The guard holds from the first frame, before the delayed spinner appears.
    assert!(agents::spinner_glyph(&harness.app).is_none());
    assert!(prompt_row(&mut harness.app).starts_with("> hello while switching"));

    harness.press(KeyCode::Enter);
    assert_eq!(harness.app.chat_input.input, "hello while switching");
    assert!(harness.app.queue.items.is_empty());
    assert!(harness.app.view.transcript.is_empty());

    assert_eq!(settle(&mut harness).await, "plan");
    assert!(!agents::switching(&harness.app));
    assert_eq!(harness.app.agents.active_policy.name, "plan");
    harness.press(KeyCode::Enter);
    assert_eq!(harness.app.chat_input.input, "");
}

#[tokio::test]
async fn a_slow_switch_swaps_the_prompt_marker_for_a_spinner_until_it_settles() {
    let mut harness = harness(true);
    harness.press(KeyCode::BackTab);
    assert_eq!(requested_policy(&mut harness).await, "plan");
    // The spinner is only armed: the marker stays until the delay fires.
    assert!(harness.app.agents.spinner_at.is_some());
    assert!(!harness.app.agents.switching_indicator);
    assert!(prompt_row(&mut harness.app).starts_with("> "));

    agents::show_switch_spinner(&mut harness.app);
    assert_eq!(agents::spinner_glyph(&harness.app), Some('⠋'));
    assert!(prompt_row(&mut harness.app).starts_with("⠋ "));
    // The label already paints the target while the server works.
    assert_eq!(agents::displayed(&harness.app).name, "plan");

    assert_eq!(settle(&mut harness).await, "plan");
    assert!(!harness.app.agents.switching_indicator);
    assert!(harness.app.agents.spinner_at.is_none());
    assert!(prompt_row(&mut harness.app).starts_with("> "));
    assert_eq!(harness.app.agents.active_policy.name, "plan");
}

#[tokio::test]
async fn a_failed_switch_clears_the_in_flight_state_and_restores_the_prompt() {
    let mut harness = harness(false);
    harness.type_text("draft");
    harness.press(KeyCode::BackTab);
    assert!(agents::switching(&harness.app));
    agents::show_switch_spinner(&mut harness.app);
    assert!(prompt_row(&mut harness.app).starts_with("⠋ draft"));

    let event = next_event(&mut harness).await;
    assert!(event.runtime.is_err());
    ui_event::apply(&mut harness.app, &harness.client, event.into());
    assert!(notice(&harness.app).is_some_and(|(severity, text)| {
        severity == Severity::Error && text.starts_with("Failed to switch approval policy: ")
    }));
    assert!(errors(&harness.app).is_empty());

    assert!(!agents::switching(&harness.app));
    assert!(!harness.app.agents.switching_indicator);
    assert!(harness.app.agents.spinner_at.is_none());
    assert!(harness.app.agents.desired.is_none());
    assert_eq!(agents::displayed(&harness.app).name, "default");
    assert!(prompt_row(&mut harness.app).starts_with("> draft"));
    // A due spinner timer after the failure must not bring the spinner back.
    agents::show_switch_spinner(&mut harness.app);
    assert!(agents::spinner_glyph(&harness.app).is_none());
}

#[tokio::test]
async fn after_a_failed_switch_the_next_cycle_steps_past_the_refused_target() {
    let mut harness = harness(false);
    harness.press(KeyCode::BackTab);
    let event = next_event(&mut harness).await;
    ui_event::apply(&mut harness.app, &harness.client, event.into());

    let (client, frames) = Client::stub_answering();
    harness.client = Arc::new(client);
    harness.frames = frames;
    harness.press(KeyCode::BackTab);
    assert_eq!(requested_policy(&mut harness).await, "accept-edits");
    settle(&mut harness).await;
    assert_eq!(harness.app.agents.active_policy.name, "accept-edits");
}

#[tokio::test]
async fn an_external_switch_rebases_the_next_cycle_on_the_new_active_policy() {
    let mut harness = harness(true);
    harness.press(KeyCode::BackTab);
    assert_eq!(requested_policy(&mut harness).await, "plan");
    settle(&mut harness).await;

    agents::apply_runtime(&mut harness.app, &runtime("accept-edits"));
    assert_eq!(harness.app.agents.active_policy.name, "accept-edits");
    harness.press(KeyCode::BackTab);
    assert_eq!(requested_policy(&mut harness).await, "default");
}

#[tokio::test]
async fn shift_tab_keeps_switching_policies_while_a_turn_runs() {
    let mut harness = harness(true);
    harness.app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    for expected in ["plan", "accept-edits"] {
        harness.press(KeyCode::BackTab);
        assert_eq!(requested_policy(&mut harness).await, expected);
        settle(&mut harness).await;
        assert_eq!(harness.app.agents.active_policy.name, expected);
    }
    assert!(matches!(
        harness.app.session.status,
        Status::Generating { .. }
    ));
}

#[tokio::test]
async fn a_press_during_a_switch_is_chased_after_it_settles_and_releases_the_guard() {
    let mut harness = harness(true);
    harness.press(KeyCode::BackTab);
    assert_eq!(requested_policy(&mut harness).await, "plan");
    agents::show_switch_spinner(&mut harness.app);
    harness.press(KeyCode::BackTab);
    // Coalesced: the press waits for the round-trip in flight, the label already on the latest target.
    assert!(harness.app.agents.desired.is_some());
    assert_eq!(agents::displayed(&harness.app).name, "accept-edits");

    assert_eq!(settle(&mut harness).await, "plan");
    assert_eq!(requested_policy(&mut harness).await, "accept-edits");
    assert!(agents::switching(&harness.app));
    assert_eq!(agents::displayed(&harness.app).name, "accept-edits");
    assert!(harness.app.agents.spinner_at.is_some());

    assert_eq!(settle(&mut harness).await, "accept-edits");
    assert_eq!(harness.app.agents.active_policy.name, "accept-edits");
    assert!(!agents::switching(&harness.app));
    assert!(!harness.app.agents.switching_indicator);
    assert!(harness.app.agents.spinner_at.is_none());
    assert!(prompt_row(&mut harness.app).starts_with("> "));
}
