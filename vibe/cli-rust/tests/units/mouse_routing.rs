//! Paint-order hit testing and press-to-release ownership.

use crossterm::event::MouseEventKind;
use ratatui::layout::Rect;

use vibe_rs::app::App;
use vibe_rs::mouse::{self, MouseTarget};

use crate::support::{down, drag, mouse, up};

#[test]
fn a_bottom_panel_only_owns_its_painted_rectangle() {
    let mut app = App::default();
    mouse::register_region(&mut app, Rect::new(0, 0, 20, 10), MouseTarget::Blocked);
    mouse::register_region(&mut app, Rect::new(0, 0, 20, 6), MouseTarget::Transcript);
    mouse::register_region(&mut app, Rect::new(0, 6, 20, 4), MouseTarget::Question);

    assert_eq!(
        mouse::target_at(&app, (5, 4)),
        Some(MouseTarget::Transcript)
    );
    assert_eq!(mouse::target_at(&app, (5, 7)), Some(MouseTarget::Question));
}

#[test]
fn a_left_button_gesture_keeps_its_starting_owner() {
    let mut app = App::default();
    mouse::register_region(&mut app, Rect::new(0, 0, 20, 6), MouseTarget::Transcript);
    mouse::register_region(&mut app, Rect::new(0, 6, 20, 4), MouseTarget::Mcp);

    assert_eq!(mouse::route(&mut app, down(5, 7)), Some(MouseTarget::Mcp));
    assert_eq!(mouse::route(&mut app, drag(5, 4)), Some(MouseTarget::Mcp));
    assert_eq!(mouse::route(&mut app, up(5, 4)), Some(MouseTarget::Mcp));
    assert_eq!(mouse::route(&mut app, up(5, 4)), None);
}

#[test]
fn sessions_page_ignores_wheel_while_loading() {
    let mut app = App::default();
    mouse::register_region(&mut app, Rect::new(0, 0, 20, 10), MouseTarget::SessionsPage);

    assert_eq!(
        mouse::route(&mut app, mouse(MouseEventKind::ScrollDown, 5, 5)),
        None
    );
    assert_eq!(app.sessions_page.browse.list.scroll(), 0);
    assert!(!app.sessions_page.browse.list.free_scroll());
}

#[test]
fn every_painted_region_remains_routable() {
    let mut app = App::default();
    let area = Rect::new(0, 0, 20, 10);
    for _ in 0..32 {
        mouse::register_region(&mut app, area, MouseTarget::Transcript);
    }
    mouse::register_region(&mut app, area, MouseTarget::Question);

    assert_eq!(mouse::target_at(&app, (5, 5)), Some(MouseTarget::Question));
}

#[test]
fn scrollbar_track_does_not_fall_through_to_its_content() {
    let mut app = App::default();
    let area = Rect::new(0, 0, 11, 10);
    mouse::register_region(&mut app, area, MouseTarget::Mcp);
    mouse::register_scrollbar(
        &mut app,
        MouseTarget::Mcp,
        Rect::new(10, 0, 1, 10),
        100,
        10,
        0,
    );

    assert_eq!(mouse::route(&mut app, down(10, 9)), None);
    assert!(!app.view.mouse.is_dragging_scrollbar());
}

#[test]
fn scrollbar_registration_is_not_capped_by_other_regions() {
    let mut app = App::default();
    for row in 0..32 {
        mouse::register_region(&mut app, Rect::new(0, row, 20, 1), MouseTarget::Transcript);
    }
    mouse::register_scrollbar(
        &mut app,
        MouseTarget::Mcp,
        Rect::new(30, 0, 1, 10),
        20,
        10,
        0,
    );

    assert_eq!(mouse::route(&mut app, down(30, 0)), None);
    assert!(app.view.mouse.is_dragging_scrollbar());
}

#[test]
fn the_auth_app_owns_the_padding_beside_its_options() {
    let mut app = App::default();
    app.mcp_oauth.open = true;
    app.mcp_oauth.auth_url = Some("https://auth".into());
    let backend = ratatui::backend::TestBackend::new(80, 24);
    let mut terminal = ratatui::Terminal::new(backend).expect("terminal");
    terminal.draw(|frame| app.draw(frame)).expect("draw");

    let row = app.mcp_oauth.list.rows_of(0).next().unwrap();
    assert_eq!(
        mouse::target_at(&app, (row.x - 1, row.y)),
        Some(MouseTarget::McpOAuth)
    );
}

#[test]
fn an_outline_click_folds_its_group_unless_a_selection_shows() {
    let mut app = App::default();
    for id in ["e1", "e2"] {
        app.view.transcript.add(&serde_json::json!({"entry": {
            "id": id,
            "type": "effect",
            "detail": {"kind": "shell", "display": {"verb": "Running"}},
            "state": {"status": "completed"},
        }}));
    }
    let key = (app.view.transcript.expandable_ids().into_iter())
        .find(|id| id.starts_with("tool-group:"))
        .expect("the two calls group");
    app.view.expanded.insert(key.clone());
    app.view.entry_hitmap = vec![(2, 5, Some(2), "e1".to_owned())];
    app.view.outline_hitmap = vec![vibe_rs::ui::transcript::Outline {
        rows: 3..5,
        columns: 0..1,
        key: key.clone(),
    }];
    // With a selection showing, the outline counts as the body: the click only clears it.
    app.selection.had_selection_at_press = true;
    mouse::toggle_effect_at(&mut app, (0, 4));
    assert!(app.view.expanded.contains(&key));
    app.selection.had_selection_at_press = false;
    mouse::toggle_effect_at(&mut app, (0, 4));
    assert!(!app.view.expanded.contains(&key));
    assert!(!app.view.expanded.contains("e1"));
}

#[test]
fn an_outline_click_anchors_on_its_groups_header() {
    let mut app = App::default();
    for id in ["e1", "e2"] {
        app.view.transcript.add(&serde_json::json!({"entry": {
            "id": id,
            "type": "effect",
            "detail": {"kind": "shell", "display": {"verb": "Running"}},
            "state": {"status": "completed"},
        }}));
    }
    let key = (app.view.transcript.expandable_ids().into_iter())
        .find(|id| id.starts_with("tool-group:"))
        .expect("the two calls group");
    app.view.expanded.insert(key.clone());
    // The group header on row 1, then the two calls under it.
    app.view.entry_hitmap = vec![
        (1, 2, None, key.clone()),
        (2, 4, Some(2), "e1".to_owned()),
        (4, 6, Some(4), "e2".to_owned()),
    ];
    app.view.entry_rows = vec![(0, 0, 4), (1, 4, 2)];
    app.view.outline_hitmap = vec![vibe_rs::ui::transcript::Outline {
        rows: 2..6,
        columns: 0..1,
        key: key.clone(),
    }];
    // A click on the outline beside the second call, which the fold hides.
    mouse::toggle_effect_at(&mut app, (0, 5));
    let anchor = app.view.scroll_anchor.expect("the fold anchors the scroll");
    assert_eq!((anchor.index, anchor.landing), (0, 1));
    assert_eq!(anchor.key.as_deref(), Some(key.as_str()));
}
