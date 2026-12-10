//! A click that drifts a cell or two on the pressed option still clicks; a longer drag or one leaving the option selects text.

use crossterm::event::MouseEvent;
use ratatui::layout::Rect;
use vibe_rs::app::{App, ModelOption};
use vibe_rs::mouse::{self, MouseTarget};

use crate::support::{down, drag, send_mouse, stub, up};

const OPTIONS: Rect = Rect::new(2, 10, 40, 4);

/// An approval dialog whose four options, on rows 10..14, sit in selectable text.
fn approval_app() -> App {
    let mut app = App::default();
    app.view.bottom_app_selection_region.area = OPTIONS;
    app.approval.list.layout_rows(4, OPTIONS);
    app
}

fn approval_gesture(app: &mut App, events: &[MouseEvent]) {
    for event in events {
        vibe_rs::approval::handle_mouse(app, &stub(), *event);
    }
}

#[test]
fn a_release_that_drifts_along_the_pressed_row_still_clicks() {
    let mut app = approval_app();

    approval_gesture(
        &mut app,
        &[down(4, 12), drag(5, 12), drag(6, 12), up(6, 12)],
    );
    assert_eq!(app.approval.list.selected(), 2);
    assert!(app.selection.region.is_none(), "the drift selects no text");
}

#[test]
fn a_drifting_release_without_drag_events_still_clicks() {
    let mut app = approval_app();

    approval_gesture(&mut app, &[down(4, 12), up(6, 12)]);
    assert_eq!(app.approval.list.selected(), 2);
}

#[test]
fn a_longer_drag_along_the_row_selects_text_instead() {
    let mut app = approval_app();

    approval_gesture(&mut app, &[down(4, 12), drag(10, 12), up(10, 12)]);
    assert_eq!(app.approval.list.selected(), 0);
    assert!(app.selection.region.is_some());
}

#[test]
fn a_release_on_another_row_cancels_the_click_and_keeps_the_selection() {
    let mut app = approval_app();

    approval_gesture(&mut app, &[down(4, 12), drag(4, 13), up(4, 13)]);
    assert_eq!(app.approval.list.selected(), 0);
    assert!(app.selection.region.is_some());
}

#[test]
fn a_drag_that_leaves_the_option_and_comes_back_stays_a_selection() {
    let mut app = approval_app();

    approval_gesture(
        &mut app,
        &[down(4, 12), drag(4, 11), drag(5, 12), up(5, 12)],
    );
    assert_eq!(app.approval.list.selected(), 0);
    assert!(app.selection.region.is_some());
}

#[test]
fn a_double_click_on_an_option_it_did_not_highlight_selects_a_word() {
    let mut app = approval_app();

    approval_gesture(&mut app, &[down(4, 12), up(4, 13), down(4, 12), up(4, 12)]);
    assert_eq!(app.approval.list.selected(), 0);
    assert!(app.selection.region.is_some());
}

#[test]
fn a_drifting_click_on_a_multi_action_list_highlights_then_confirms() {
    let mut app = App::default();
    mouse::register_region(&mut app, Rect::new(0, 0, 80, 20), MouseTarget::ModelPicker);
    app.model_picker.models = vec![ModelOption {
        alias: "a".into(),
        thinking_levels: vec!["low".into(), "high".into()],
        ..Default::default()
    }];
    app.model_picker.open = true;
    app.model_picker
        .list
        .layout_rows(2, Rect::new(0, 0, 80, 20));
    let drifting_click = |app: &mut App| {
        for event in [down(4, 1), drag(6, 1), up(6, 1)] {
            send_mouse(app, event);
        }
    };

    drifting_click(&mut app);
    assert_eq!(app.model_picker.list.selected(), 1);
    assert!(app.model_picker.open, "the first click only highlights");

    drifting_click(&mut app);
    assert!(
        app.thinking_picker.open,
        "a click on the highlight confirms"
    );
}
