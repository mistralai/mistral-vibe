//! Navigation mode on the conversation over other surfaces: rewind hides the cursor, and Enter opens only a subagent the list shows.

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::session_nav;

use crate::session_nav_copy::banded;
use crate::session_nav_support::{conversation, navigate, worked_turn};
use crate::support::{message, press, redraw};

#[test]
fn rewind_over_the_mode_hides_the_conversation_cursor() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    app.rewind.open = true;
    let buffer = redraw(&mut app);
    assert_eq!(app.focus(), vibe_rs::focus::Focus::Rewind);
    assert!(
        banded(&buffer, 0).is_empty(),
        "rewind's own highlight is the only one"
    );
    app.rewind.open = false;
    let buffer = redraw(&mut app);
    assert!(
        !banded(&buffer, 0).is_empty(),
        "closing rewind brings the cursor back"
    );
}

#[test]
fn enter_opens_only_a_subagent_the_list_still_shows() {
    let spawn = json!({
        "id": "spawn", "type": "effect", "generationStatus": "completed",
        "detail": {"kind": "subagent", "toolName": "subagent.spawn",
            "input": {"task": "find"}, "childSessionId": "gone",
            "display": {"verb": "Exploring", "settledVerb": "Explored", "settledMessage": "find"}},
        "state": {"status": "completed"},
    });
    let mut app = conversation(vec![message("u1", "user", "delegate"), spawn], false);
    app.subagents.status_list_enabled = true;
    navigate(&mut app);
    let item = session_nav::current(&app).cloned().expect("the call");
    assert_eq!(
        session_nav::child_session(&app, &item),
        None,
        "no listed child, no view"
    );
    press(&mut app, KeyCode::Enter);
    assert_eq!(app.subagents.viewed_subagent_id, None);
    assert!(
        session_nav::active(&app),
        "Enter folds in place instead of leaving the mode"
    );
}

#[test]
fn tab_and_shift_tab_walk_the_conversation_and_never_cycle_the_policy() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    let policy = app.agents.desired.clone();
    let back_tab =
        crossterm::event::KeyEvent::new(KeyCode::BackTab, crossterm::event::KeyModifiers::SHIFT);
    crate::support::send_key(&mut app, back_tab);
    assert!(
        session_nav::active(&app),
        "Shift+Tab stays in the conversation"
    );
    assert_eq!(
        app.agents.desired, policy,
        "and leaves the approval policy alone"
    );
    assert_eq!(
        crate::session_nav_support::cursor(&app).map(|c| c.0),
        Some("turn-details:u1".into())
    );
    press(&mut app, KeyCode::Tab);
    assert_eq!(
        crate::session_nav_support::cursor(&app).map(|c| c.0),
        Some("a2".into())
    );
}

#[test]
fn a_second_right_before_the_frame_enters_instead_of_folding_back() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Right);
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    assert!(
        app.view.expanded.contains("turn-details:u1"),
        "the group stays open"
    );
    assert_eq!(
        crate::session_nav_support::cursor(&app).map(|c| c.0),
        Some("a1".into())
    );
}

#[test]
fn a_steered_prompt_with_no_rule_keeps_its_row_in_the_band() {
    let mut steer = message("u2", "user", "steered");
    steer["source"] = json!("turn_steer");
    let mut app = conversation(
        vec![
            message("u1", "user", "go"),
            message("a1", "assistant", "on it"),
            steer,
            message("a2", "assistant", "done"),
        ],
        true,
    );
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    let buffer = redraw(&mut app);
    let rows = banded(&buffer, 0);
    assert!(
        rows.iter().any(|row| row.contains("steered")),
        "a steer paints no rule under it, so its only row stays in the band: {rows:?}"
    );
}
