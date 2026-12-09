//! A sent prompt's collapsed pastes fold open and shut one by one, never from a click on the prompt's row.

use std::sync::Arc;

use ratatui::layout::Rect;

use vibe_rs::app::App;
use vibe_rs::collapsed_pastes::CollapsedPastes;
use vibe_rs::mouse::{self, MouseTarget};
use vibe_rs::transcript::paste_key;

use crate::common::entries::{reasoning, user};
use crate::support::click;

const FIRST: &str = "row 1\nrow 2";
const SECOND: &str = "line 1\nline 2";
const ROW: u16 = 2;

/// A settled frame: one prompt sending `FIRST` and `SECOND` collapsed, painted on `ROW`.
fn transcript() -> App {
    let text = format!("see {FIRST} and {SECOND}");
    let mut pastes = CollapsedPastes::default();
    pastes.remember(Arc::from(FIRST));
    pastes.remember(Arc::from(SECOND));
    let display = pastes.display(&text).expect("the pastes are marked");
    let mut app = App::default();
    let prompt = user("p1", &text).set("userDisplayContent", display);
    app.view.transcript.add(&prompt.wrapped());
    app.view.selection_region.area = Rect::new(0, 0, 40, 10);
    mouse::register_region(&mut app, Rect::new(0, 0, 40, 10), MouseTarget::Transcript);
    app.view.entry_hitmap = vec![(ROW, ROW + 3, Some(ROW), "p1".to_owned())];
    app
}

fn open(app: &App) -> [bool; 2] {
    [0, 1].map(|index| app.view.expanded.contains(&paste_key("p1", index)))
}

fn toggle(app: &mut App, id: &str) -> Option<bool> {
    app.view.transcript.toggle_fold(&mut app.view.expanded, id)
}

fn toggle_all(app: &mut App) -> Option<bool> {
    app.view
        .transcript
        .toggle_pastes(&mut app.view.expanded, "p1")
}

#[test]
fn each_paste_folds_on_its_own_and_the_prompt_row_toggles_none() {
    let mut app = transcript();

    assert!(app.view.transcript.folds("p1"));
    assert_eq!(
        toggle(&mut app, "p1"),
        None,
        "the prompt's own id folds nothing"
    );
    click(&mut app, 5, ROW);
    assert_eq!(open(&app), [false, false]);

    assert_eq!(toggle(&mut app, &paste_key("p1", 1)), Some(true));
    assert_eq!(open(&app), [false, true]);
    assert_eq!(
        toggle(&mut app, &paste_key("p1", 2)),
        None,
        "no third paste"
    );
}

#[test]
fn the_prompt_shuts_every_paste_when_one_shows_else_opens_them_all() {
    let mut app = transcript();
    toggle(&mut app, &paste_key("p1", 0));

    assert_eq!(toggle_all(&mut app), Some(false));
    assert_eq!(open(&app), [false, false]);
    assert_eq!(toggle_all(&mut app), Some(true));
    assert_eq!(open(&app), [true, true]);
}

#[test]
fn a_prompt_without_a_paste_does_not_fold() {
    let mut app = App::default();
    app.view.transcript.add(&user("p1", "hello").wrapped());

    assert!(!app.view.transcript.folds("p1"));
    assert_eq!(toggle_all(&mut app), None);
    assert_eq!(toggle(&mut app, &paste_key("p1", 0)), None);
}

#[test]
fn a_paste_shown_in_full_stays_so_through_the_bulk_tool_toggle() {
    let mut app = transcript();
    app.view
        .transcript
        .add(&reasoning("r1", "why").completed().wrapped());

    toggle(&mut app, &paste_key("p1", 1));
    app.toggle_tools();
    app.toggle_tools();

    assert_eq!(open(&app), [false, true]);
}
