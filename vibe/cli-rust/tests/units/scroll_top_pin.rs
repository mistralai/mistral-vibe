//! Home holds the transcript top while older history pages in, until a scroll lowers it or paging ends.

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::transcript::HistoryCursor;
use vibe_rs::utils::scroll::{absorb_growth, hold_top};

use crate::support::{message, press, redraw};

/// A resumed session of `count` two-paragraph replies, with older history before it.
fn resumed_with(count: usize) -> App {
    let history: Vec<_> = (0..count)
        .map(|i| message(&format!("m{i}"), "assistant", &format!("m{i}\n\nmore {i}")))
        .collect();
    let state = json!({"eventId": 1, "session": {"id": "s"}, "historyBeforeCursor": "m0",
        "history": history});
    let mut app = App::default();
    app.view
        .transcript
        .load_snapshot(&serde_json::from_value(state).unwrap());
    app.session.session_id = Some("s".into());
    redraw(&mut app);
    app
}

/// A resumed session taller than the screen.
fn resumed() -> App {
    resumed_with(20)
}

/// Press Home and settle on the top it pins.
fn home(app: &mut App) {
    press(app, KeyCode::Home);
    redraw(app);
    app.view.scroll = app.view.scroll_target;
    redraw(app);
}

#[test]
fn end_while_paging_releases_the_top() {
    let mut app = resumed();
    home(&mut app);
    assert!(app.view.top_pin.is_some() && app.view.at_top);
    press(&mut app, KeyCode::End);
    redraw(&mut app);
    redraw(&mut app);
    assert_eq!((app.view.top_pin, app.view.scroll_target), (None, 0));
}

#[test]
fn home_on_a_fitting_history_lands_on_the_top_once_a_page_overflows_it() {
    let mut app = resumed_with(2);
    press(&mut app, KeyCode::Home);
    redraw(&mut app);
    land_tall_page(&mut app);
    assert!(
        app.view.at_top,
        "the page landed with the view at the bottom"
    );
}

#[test]
fn a_reset_to_the_bottom_releases_a_fitting_top() {
    let mut app = resumed_with(2);
    press(&mut app, KeyCode::Home);
    redraw(&mut app);
    app.view.to_bottom();
    land_tall_page(&mut app);
    assert_eq!((app.view.top_pin, app.view.scroll_target), (None, 0));
}

#[test]
fn a_restored_scroll_state_keeps_paging_to_the_top() {
    let mut app = resumed();
    home(&mut app);
    let saved = app.view.scroll_state();
    app.view.to_bottom();
    redraw(&mut app);
    app.view.restore_scroll(saved);
    land_tall_page(&mut app);
    assert!(app.view.at_top, "the page landed below the top");
}

/// Land an older page tall enough to overflow the screen, then settle.
fn land_tall_page(app: &mut App) {
    let cursor = HistoryCursor {
        session_id: "s".into(),
        before: "m0".into(),
    };
    let page = (0..20)
        .map(|i| message(&format!("o{i}"), "assistant", &format!("o{i}\n\nmore")))
        .collect();
    let added = app.view.transcript.prepend_history(&cursor, page, None);
    app.view
        .transcript_cache
        .start_older_history(added.unwrap_or_default());
    while app
        .view
        .transcript_cache
        .advance_history(&app.view.transcript)
    {
        redraw(app);
    }
    redraw(app);
    app.view.scroll = app.view.scroll_target;
    redraw(app);
}

#[test]
fn end_on_a_fitting_history_releases_the_top() {
    let mut app = resumed_with(2);
    press(&mut app, KeyCode::Home);
    redraw(&mut app);
    press(&mut app, KeyCode::End);
    redraw(&mut app);
    assert_eq!(app.view.top_pin, None);
}

#[test]
fn a_pinned_top_stays_still_as_a_turn_streams_below() {
    let mut app = resumed();
    home(&mut app);
    app.view
        .transcript
        .add(&json!({"entry": message("new", "assistant", "streamed\n\nbelow")}));
    redraw(&mut app);
    assert!(app.view.top_pin.is_some());
    assert_eq!(
        app.view.scroll, app.view.scroll_target,
        "the shown lines moved"
    );
}

#[test]
fn the_pin_follows_the_top_as_older_rows_land_above() {
    let (mut pin, mut target) = (Some(u16::MAX), u16::MAX);
    hold_top(&mut pin, &mut target, 40, true);
    assert_eq!((pin, target), (Some(40), 40));
    hold_top(&mut pin, &mut target, 90, true);
    assert_eq!(
        (pin, target),
        (Some(90), 90),
        "a landed page moves the top up"
    );
}

#[test]
fn a_lowered_target_lets_go() {
    let mut pin = Some(40);
    let mut target = 0;
    hold_top(&mut pin, &mut target, 90, true);
    assert_eq!(
        (pin, target),
        (None, 0),
        "End or a session switch keeps its target"
    );
    let mut pin = Some(40);
    let mut target = 38;
    hold_top(&mut pin, &mut target, 90, true);
    assert_eq!(
        (pin, target),
        (None, 38),
        "a wheel notch down keeps its target"
    );
}

#[test]
fn a_shrink_below_the_view_keeps_the_pin() {
    let (mut pin, mut target, mut scroll) = (Some(40), 40, 40);
    absorb_growth(&mut scroll, &mut target, &mut pin, -5, false);
    hold_top(&mut pin, &mut target, 35, true);
    assert_eq!((pin, target, scroll), (Some(35), 35, 35));
}

#[test]
fn a_raised_target_keeps_the_pin() {
    let (mut pin, mut target) = (Some(40), 42);
    hold_top(&mut pin, &mut target, 90, true);
    assert_eq!((pin, target), (Some(90), 90));
}

#[test]
fn the_last_frame_of_paging_still_lands_on_the_top() {
    let (mut pin, mut target) = (Some(40), 40);
    hold_top(&mut pin, &mut target, 90, false);
    assert_eq!((pin, target), (None, 90));
}

#[test]
fn without_a_pin_the_target_is_left_alone() {
    let (mut pin, mut target) = (None, 12);
    hold_top(&mut pin, &mut target, 90, true);
    assert_eq!((pin, target), (None, 12));
}
