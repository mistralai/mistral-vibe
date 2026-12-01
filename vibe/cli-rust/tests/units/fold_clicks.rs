//! Regression: rapid clicks on a foldable entry chained into word selection instead of toggling it.

use ratatui::layout::Rect;

use vibe_rs::app::App;
use vibe_rs::mouse::{self, MouseTarget};
use vibe_rs::selection::Granularity;

use crate::common::entries::reasoning;
use crate::support::{click, down, drag, send_mouse, up};

/// Screen rows the reasoning entry occupies, and a column inside the transcript.
const ENTRY_TOP: u16 = 2;
const ENTRY_BOTTOM: u16 = 5;
const COLUMN: u16 = 5;
const ON_ENTRY: (u16, u16) = (COLUMN, ENTRY_TOP);
const ON_BODY: (u16, u16) = (COLUMN, ENTRY_TOP + 1);
const PLAIN_TEXT: (u16, u16) = (COLUMN, ENTRY_BOTTOM + 2);

/// A settled frame: one foldable reasoning entry above plain transcript rows.
fn transcript() -> App {
    let mut app = App::default();
    app.view
        .transcript
        .add(&reasoning("r1", "why").completed().wrapped());
    app.view.selection_region.area = Rect::new(0, 0, 40, 10);
    mouse::register_region(&mut app, Rect::new(0, 0, 40, 10), MouseTarget::Transcript);
    app.view.entry_hitmap = vec![(ENTRY_TOP, ENTRY_BOTTOM, Some(ENTRY_TOP), "r1".to_owned())];
    app
}

fn expanded(app: &App) -> bool {
    app.view.expanded.contains("r1")
}

#[test]
fn every_click_of_a_double_or_triple_click_toggles_the_entry() {
    let mut app = transcript();

    let states: Vec<bool> = (0..3)
        .map(|_| {
            click(&mut app, ON_ENTRY.0, ON_ENTRY.1);
            expanded(&app)
        })
        .collect();

    assert_eq!(states, [true, false, true]);
    assert!(app.selection.region.is_none());
}

#[test]
fn a_drag_onto_the_next_cell_selects_both_cells_without_toggling() {
    let mut app = transcript();
    let next = (COLUMN + 1, ENTRY_TOP);

    send_mouse(&mut app, down(ON_ENTRY.0, ON_ENTRY.1));
    send_mouse(&mut app, drag(next.0, next.1));
    send_mouse(&mut app, up(next.0, next.1));

    assert!(!expanded(&app));
    let selection = app.selection.region.as_ref().expect("a two-cell selection");
    assert_eq!((selection.anchor.0, selection.head.0), (ON_ENTRY.0, next.0));
    assert!(selection.pending_copy);
}

#[test]
fn a_double_click_on_plain_text_still_selects_a_word() {
    let mut app = transcript();

    click(&mut app, PLAIN_TEXT.0, PLAIN_TEXT.1);
    click(&mut app, PLAIN_TEXT.0, PLAIN_TEXT.1);

    assert_eq!(app.selection.granularity, Granularity::Word);
    assert!(app.selection.region.is_some());
}

#[test]
fn with_a_selection_showing_a_double_click_on_the_body_selects_a_word_and_keeps_it_open() {
    let mut app = transcript();
    app.view.expanded.insert("r1".to_owned());
    let drag_end = (COLUMN + 3, PLAIN_TEXT.1);
    send_mouse(&mut app, down(PLAIN_TEXT.0, PLAIN_TEXT.1));
    send_mouse(&mut app, drag(drag_end.0, drag_end.1));
    send_mouse(&mut app, up(drag_end.0, drag_end.1));

    click(&mut app, ON_BODY.0, ON_BODY.1);
    click(&mut app, ON_BODY.0, ON_BODY.1);

    assert!(expanded(&app));
    assert_eq!(app.selection.granularity, Granularity::Word);
    assert!(app.selection.region.is_some());
}

#[test]
fn a_click_after_a_collapse_lands_as_a_single_click() {
    let mut app = transcript();
    app.view.expanded.insert("r1".to_owned());
    click(&mut app, ON_BODY.0, ON_BODY.1);
    assert!(!expanded(&app));
    // Collapsed, the entry keeps only its header row: plain text now sits under the pointer.
    app.view.entry_hitmap = vec![(ENTRY_TOP, ENTRY_TOP + 1, Some(ENTRY_TOP), "r1".to_owned())];

    click(&mut app, ON_BODY.0, ON_BODY.1);

    assert_eq!(app.selection.granularity, Granularity::Char);
    assert!(app.selection.region.is_none());
    assert!(!expanded(&app));
}
