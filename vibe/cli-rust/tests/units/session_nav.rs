//! Navigation mode on the conversation: Ctrl+X lands on the newest item on screen, the arrows walk items and groups, and each item's keys act on it.

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::focus::Focus;
use vibe_rs::rail::nav::{self, Chrome};
use vibe_rs::session_nav::{self, Kind};

use crate::session_nav_support::{conversation, cursor, navigate, worked_turn};
use crate::support::{message, press, redraw};

#[test]
fn ctrl_x_lands_on_the_newest_item_and_the_arrows_walk_back() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    assert_eq!(app.focus(), Focus::Rail);
    assert_eq!(cursor(&app), Some(("a2".into(), Kind::Assistant)));

    press(&mut app, KeyCode::Up);
    assert_eq!(
        cursor(&app),
        Some(("turn-details:u1".into(), Kind::WorkedFor))
    );
    press(&mut app, KeyCode::Char('k'));
    assert_eq!(cursor(&app), Some(("u1".into(), Kind::User)));
    press(&mut app, KeyCode::Up);
    assert_eq!(
        cursor(&app),
        Some(("u1".into(), Kind::User)),
        "the oldest item clamps"
    );

    press(&mut app, KeyCode::Char('j'));
    press(&mut app, KeyCode::Down);
    press(&mut app, KeyCode::Down);
    assert!(
        !session_nav::active(&app),
        "Down past the newest item leaves the conversation"
    );
    assert_eq!(nav::chip(&app), Some(vibe_rs::rail::Item::Search));
    press(&mut app, KeyCode::Down);
    assert_eq!(nav::focused(&app), Some(Chrome::Thinking));
    press(&mut app, KeyCode::Up);
    assert_eq!(nav::chip(&app), Some(vibe_rs::rail::Item::Search));
    press(&mut app, KeyCode::Up);
    redraw(&mut app);
    assert_eq!(
        cursor(&app),
        Some(("a2".into(), Kind::Assistant)),
        "Up from the rail comes back"
    );
}

#[test]
fn right_unfolds_then_enters_and_left_folds_then_leaves_like_a_tree() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    assert!(
        app.view.expanded.contains("turn-details:u1"),
        "Right unfolds the group"
    );
    assert_eq!(
        cursor(&app).map(|c| c.1),
        Some(Kind::WorkedFor),
        "and stays on it"
    );
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    assert_eq!(
        cursor(&app),
        Some(("a1".into(), Kind::Assistant)),
        "Right on an open group lands on its first step"
    );

    press(&mut app, KeyCode::Down);
    assert_eq!(cursor(&app).map(|c| c.1), Some(Kind::ToolGroup));
    press(&mut app, KeyCode::Char('l'));
    redraw(&mut app);
    assert!(
        app.view.expanded.contains("tool-group:t1"),
        "Right unfolds a nested tool group too"
    );
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    assert_eq!(cursor(&app), Some(("t1".into(), Kind::Tool)));

    press(&mut app, KeyCode::Left);
    assert_eq!(
        cursor(&app).map(|c| c.1),
        Some(Kind::ToolGroup),
        "Left leaves a folded step"
    );
    press(&mut app, KeyCode::Char('h'));
    redraw(&mut app);
    assert!(
        !app.view.expanded.contains("tool-group:t1"),
        "Left folds the open group under the cursor"
    );
    press(&mut app, KeyCode::Left);
    assert_eq!(
        cursor(&app),
        Some(("turn-details:u1".into(), Kind::WorkedFor))
    );
    press(&mut app, KeyCode::Char(' '));
    redraw(&mut app);
    assert!(
        !app.view.expanded.contains("turn-details:u1"),
        "Space folds it back"
    );
}

#[test]
fn each_item_offers_only_its_own_keys() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    let keys = |app: &App| {
        let hints = session_nav::hints(app).unwrap_or_default();
        hints
            .iter()
            .map(|(key, _)| *key)
            .collect::<Vec<_>>()
            .join(" ")
    };
    assert_eq!(
        keys(&app),
        "↑↓/jk c m Esc",
        "an agent message copies text or Markdown; ←→ only act on groups"
    );
    press(&mut app, KeyCode::Up);
    assert_eq!(
        keys(&app),
        "↑↓←→/hjkl Space/Enter Esc",
        "a group only folds"
    );
    press(&mut app, KeyCode::Up);
    assert_eq!(keys(&app), "↑↓/jk c r Esc", "a prompt copies or rewinds");
}

#[test]
fn ctrl_x_without_a_conversation_keeps_landing_on_the_input_box() {
    let mut app = conversation(Vec::new(), true);
    navigate(&mut app);
    assert!(!session_nav::active(&app));
    assert_eq!(nav::focused(&app), Some(Chrome::Model));
}

#[test]
fn a_cursor_whose_item_folds_away_stays_on_the_group_holding_it() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    assert_eq!(cursor(&app), Some(("a1".into(), Kind::Assistant)));
    session_nav::toggle(&mut app, "turn-details:u1");
    redraw(&mut app);
    assert_eq!(
        cursor(&app),
        Some(("turn-details:u1".into(), Kind::WorkedFor)),
        "folding the group from elsewhere keeps the cursor on it, not on the newest item"
    );
}

#[test]
fn enter_on_a_subagent_call_folds_it_when_the_subagent_list_is_off() {
    let spawn = json!({
        "id": "spawn", "type": "effect", "generationStatus": "completed",
        "detail": {"kind": "subagent", "toolName": "subagent.spawn",
            "input": {"task": "find"}, "childSessionId": "child",
            "display": {"verb": "Exploring", "settledVerb": "Explored", "settledMessage": "find"}},
        "state": {"status": "completed"},
    });
    let mut app = conversation(vec![message("u1", "user", "delegate"), spawn], false);
    app.subagents.status_list_enabled = false;
    navigate(&mut app);
    assert_eq!(cursor(&app), Some(("spawn".into(), Kind::Subagent)));
    let hints = session_nav::hints(&app).unwrap_or_default();
    assert!(
        !hints.iter().any(|(_, action)| *action == "open"),
        "no subagent view to open: {hints:?}"
    );
    press(&mut app, KeyCode::Enter);
    assert_eq!(app.subagents.viewed_subagent_id, None);
}

#[test]
fn a_later_step_folding_away_keeps_the_cursor_on_its_group() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    for _ in 0..2 {
        press(&mut app, KeyCode::Right);
        redraw(&mut app);
    }
    press(&mut app, KeyCode::Down);
    for _ in 0..2 {
        press(&mut app, KeyCode::Right);
        redraw(&mut app);
    }
    press(&mut app, KeyCode::Down);
    assert_eq!(cursor(&app), Some(("t2".into(), Kind::Tool)));
    session_nav::toggle(&mut app, "turn-details:u1");
    redraw(&mut app);
    assert_eq!(
        cursor(&app),
        Some(("turn-details:u1".into(), Kind::WorkedFor)),
        "a step past the group's first one still finds the folded group"
    );
}

#[test]
fn ctrl_x_inside_the_mode_keeps_the_cursor() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Up);
    navigate(&mut app);
    assert_eq!(cursor(&app), Some(("u1".into(), Kind::User)));
}

#[test]
fn a_conversation_with_nothing_to_walk_hands_ctrl_x_to_the_input_box() {
    let mut pending = message("u1", "user", "queued");
    pending["pending"] = json!(true);
    let mut app = conversation(vec![pending], true);
    assert!(
        session_nav::reachable(&app),
        "the prompt counts as an entry"
    );
    navigate(&mut app);
    assert!(!session_nav::active(&app), "no item takes the cursor");
    assert_eq!(nav::chip(&app), Some(vibe_rs::rail::Item::Search));
    press(&mut app, KeyCode::Down);
    assert_eq!(nav::focused(&app), Some(Chrome::Thinking));
}

#[test]
fn only_one_spot_is_highlighted_at_a_time() {
    let mut app = conversation(worked_turn(), true);
    app.todo_tracker
        .record(vec![vibe_rs::todo_tracker::TodoItem {
            id: "1".into(),
            content: "Run the suite".into(),
            status: vibe_rs::todo_tracker::TodoStatus::InProgress,
        }]);
    navigate(&mut app);
    assert!(session_nav::active(&app));
    assert_eq!(
        nav::chip(&app),
        None,
        "no chip while the cursor is on the conversation"
    );
    assert_eq!(nav::focused(&app), None, "nor a chrome target");

    press(&mut app, KeyCode::Down);
    redraw(&mut app);
    assert!(
        !session_nav::active(&app),
        "Down past the newest item reaches the chips"
    );
    assert!(nav::chip(&app).is_some(), "the chip alone is highlighted");
}

#[test]
fn a_group_header_folding_away_keeps_the_cursor_on_the_group_holding_it() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    press(&mut app, KeyCode::Down);
    assert_eq!(cursor(&app).map(|c| c.1), Some(Kind::ToolGroup));
    session_nav::toggle(&mut app, "turn-details:u1");
    redraw(&mut app);
    assert_eq!(
        cursor(&app),
        Some(("turn-details:u1".into(), Kind::WorkedFor)),
        "a nested group's header lands on the group that folded it"
    );
}

#[test]
fn a_pending_right_does_not_outlive_leaving_the_mode() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    press(&mut app, KeyCode::Right);
    press(&mut app, KeyCode::Esc);
    navigate(&mut app);
    assert_eq!(
        cursor(&app).map(|c| c.0),
        Some("a2".into()),
        "Ctrl+X after leaving lands on the newest item, not inside the group"
    );
}
