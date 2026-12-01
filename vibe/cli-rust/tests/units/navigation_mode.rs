//! Ctrl+X navigation mode: the chips, the composer title's model, thinking level and mode, and the footer's cwd and context.

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::focus::Focus;
use vibe_rs::rail::nav::{self, Chrome};
use vibe_rs::rail::{self, Item};

use crate::rail::with_items;
use crate::support::{ctrl, press, redraw, row, send_key};

/// A ready session with two approval policies, painted at 80x24.
fn ready(mut app: App) -> App {
    vibe_rs::agents::apply_runtime(
        &mut app,
        &json!({"runtime": {
        "activeApprovalPolicy": {"name": "ask", "displayName": "Ask"},
        "approvalPolicies": [
            {"name": "ask", "displayName": "Ask", "description": "Ask before every tool"},
            {"name": "accept-edits", "displayName": "Accept edits"},
        ]}}),
    );
    app.session.session_id = Some("session".into());
    app.session.cwd = Some("/tmp/project".into());
    app.session.tokens = (0, 600_000);
    app.session.startup_config.active_model = "mistral-medium-3.5[high]".into();
    app.session.startup_config.default_approval_policy = "ask".into();
    app.set_status(Status::Ready);
    redraw(&mut app);
    app
}

#[test]
fn without_chips_ctrl_x_lands_on_the_model_and_the_arrows_walk_the_title_and_footer() {
    let mut app = ready(App::default());
    send_key(&mut app, ctrl('x'));
    assert_eq!(app.focus(), Focus::Rail);
    assert_eq!(nav::focused(&app), Some(Chrome::Model));

    press(&mut app, KeyCode::Right);
    assert_eq!(nav::focused(&app), Some(Chrome::Thinking));
    press(&mut app, KeyCode::Char('l'));
    assert_eq!(nav::focused(&app), Some(Chrome::Mode));
    press(&mut app, KeyCode::Right);
    assert_eq!(nav::focused(&app), Some(Chrome::Model), "a row wraps");

    press(&mut app, KeyCode::Down);
    assert_eq!(
        nav::focused(&app),
        Some(Chrome::Context),
        "the nearest footer target"
    );
    press(&mut app, KeyCode::Tab);
    assert_eq!(nav::focused(&app), Some(Chrome::Cwd));
    press(&mut app, KeyCode::Up);
    assert_eq!(
        nav::focused(&app),
        Some(Chrome::Model),
        "the nearest title target"
    );

    press(&mut app, KeyCode::Esc);
    assert_eq!(app.focus(), Focus::Composer);
    assert_eq!(nav::focused(&app), None);
}

#[test]
fn a_target_the_frame_no_longer_paints_hands_the_arrows_to_a_painted_one() {
    let mut app = ready(App::default());
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Right);
    assert_eq!(nav::focused(&app), Some(Chrome::Thinking));
    app.session.startup_config.active_model = "mistral-medium-3.5".into();
    redraw(&mut app);
    assert_eq!(nav::focused(&app), Some(Chrome::Model));
    press(&mut app, KeyCode::Right);
    assert_eq!(
        nav::focused(&app),
        Some(Chrome::Mode),
        "the arrows still move"
    );
}

#[test]
fn without_mouse_capture_ctrl_x_is_named_once_whatever_the_rail_shows() {
    let named = |app: &mut App| {
        let buffer = redraw(app);
        let text: String = (0..buffer.area.height).map(|y| row(&buffer, y)).collect();
        text.matches("Ctrl+X").count()
    };
    let mut app = ready(App::default());
    app.session.startup_config.enable_mouse_capture = false;
    assert_eq!(named(&mut app), 1, "the composer names it without chips");

    let mut app = ready(with_items(false));
    app.session.startup_config.enable_mouse_capture = false;
    redraw(&mut app);
    assert_eq!(
        named(&mut app),
        1,
        "the rail's lead hint names it; the composer does not repeat it"
    );
}

#[tokio::test]
async fn enter_saves_the_default_only_once_the_switch_succeeds() {
    let mut app = ready(App::default());
    vibe_rs::mode_picker::open(&mut app);
    press(&mut app, KeyCode::Char('j'));
    press(&mut app, KeyCode::Enter);
    assert_eq!(
        app.mode_picker.pending_default.as_deref(),
        Some("accept-edits")
    );
    vibe_rs::mode_picker::switched(&mut app, &crate::support::stub(), "accept-edits", false);
    assert_eq!(
        app.mode_picker.pending_default, None,
        "a refused switch saves nothing"
    );

    vibe_rs::mode_picker::open(&mut app);
    press(&mut app, KeyCode::Char('s'));
    assert_eq!(app.mode_picker.pending_default, None, "s never saves");

    app.agents.desired = Some("accept-edits".into());
    vibe_rs::mode_picker::open(&mut app);
    press(&mut app, KeyCode::Enter);
    assert_eq!(
        app.mode_picker.pending_default.as_deref(),
        Some("accept-edits"),
        "a mode still switching waits for its answer before it is saved"
    );
}

#[test]
fn up_from_the_title_reaches_the_chips_and_down_comes_back() {
    let mut app = ready(with_items(false));
    send_key(&mut app, ctrl('x'));
    assert_eq!(rail::selected(&app), Some(Item::Goal), "chips come first");
    press(&mut app, KeyCode::Down);
    assert!(
        nav::focused(&app).is_some(),
        "Down leaves the chips for the title"
    );
    press(&mut app, KeyCode::Up);
    assert_eq!(nav::focused(&app), None);
    assert_eq!(app.focus(), Focus::Rail);
}

#[test]
fn the_focused_target_shows_its_keys_on_the_composer_border() {
    let mut app = ready(App::default());
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Down);
    press(&mut app, KeyCode::Left);
    assert_eq!(nav::focused(&app), Some(Chrome::Cwd));
    let buffer = redraw(&mut app);
    let text: Vec<String> = (0..buffer.area.height).map(|y| row(&buffer, y)).collect();
    assert!(
        text.iter()
            .any(|line| line.contains("↑↓←→/hjkl navigate  Enter copy  Esc leave")),
        "{text:#?}"
    );
}

#[test]
fn enter_on_the_mode_opens_the_mode_picker_on_the_running_mode() {
    let mut app = ready(App::default());
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Left);
    assert_eq!(nav::focused(&app), Some(Chrome::Mode));
    press(&mut app, KeyCode::Enter);
    assert_eq!(app.focus(), Focus::ModePicker);
    assert_eq!(app.mode_picker.list.selected(), 0);

    let buffer = redraw(&mut app);
    let text: Vec<String> = (0..buffer.area.height).map(|y| row(&buffer, y)).collect();
    assert!(
        text.iter().any(|line| line.contains("› ask default")),
        "{text:#?}"
    );
    assert!(
        text.iter()
            .any(|line| line.contains("Enter save  s session only")),
        "{text:#?}"
    );

    press(&mut app, KeyCode::Esc);
    assert_eq!(
        app.focus(),
        Focus::Rail,
        "closing the picker returns to navigation"
    );
    assert_eq!(nav::focused(&app), Some(Chrome::Mode));
}

#[tokio::test]
async fn enter_and_s_in_the_mode_picker_switch_the_session() {
    for code in [KeyCode::Enter, KeyCode::Char('s')] {
        let mut app = ready(App::default());
        vibe_rs::mode_picker::open(&mut app);
        press(&mut app, KeyCode::Char('j'));
        press(&mut app, code);
        assert!(!app.mode_picker.open);
        assert_eq!(vibe_rs::agents::displayed(&app).name, "accept-edits");
    }
}

#[test]
fn a_letter_that_is_no_target_leaves_and_types_into_the_prompt() {
    let mut app = ready(App::default());
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Char('q'));
    assert_eq!(app.focus(), Focus::Composer);
    assert_eq!(app.chat_input.input, "q");
}

#[test]
fn entering_navigation_mode_records_one_event_per_stay() {
    let mut app = ready(App::default());
    let (tx, mut rx) = tokio::sync::mpsc::channel(vibe_rs::telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);
    let mut entries = || {
        std::iter::from_fn(|| rx.try_recv().ok())
            .filter(|event| event.name == vibe_rs::telemetry::event::NAVIGATION_MODE_STARTED)
            .map(|event| event.properties)
            .collect::<Vec<_>>()
    };

    send_key(&mut app, ctrl('x'));
    send_key(&mut app, ctrl('x'));
    let first = entries();
    assert_eq!(first.len(), 1, "Ctrl+X inside the mode is no new entry");
    assert_eq!(first[0]["landed_on"], "input_box");
    assert_eq!(first[0]["has_mouse_capture"], true);

    press(&mut app, KeyCode::Esc);
    send_key(&mut app, ctrl('x'));
    assert_eq!(entries().len(), 1, "leaving and coming back is a new entry");
}

#[test]
fn enter_on_the_model_names_why_the_session_cannot_take_it() {
    let mut app = ready(App::default());
    app.session.shell_operation_id = Some("shell".into());
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Enter);
    let notice = crate::feedback_support::notice_text(&app).unwrap_or_default();
    assert!(notice.contains("shell command"), "{notice:?}");

    app.session.shell_operation_id = None;
    app.set_status(Status::Starting);
    press(&mut app, KeyCode::Enter);
    let notice = crate::feedback_support::notice_text(&app).unwrap_or_default();
    assert!(notice.contains("not ready"), "{notice:?}");
}

#[test]
fn ctrl_x_over_an_open_window_leaves_the_composer_targets_alone() {
    let mut app = ready(with_items(false));
    rail::open(&mut app, &crate::support::stub(), Item::Goal);
    app.rail.hidden = rail::items(&app);
    send_key(&mut app, ctrl('x'));
    assert_eq!(
        app.rail.chrome, None,
        "no chip fits, yet the window keeps the keyboard"
    );
    assert_eq!(app.focus(), Focus::RailWindow);
}
