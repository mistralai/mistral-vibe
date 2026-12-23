//! A paragraph gesture covers whole logical lines: the rows a soft wrap cut from each.

use ratatui::layout::Rect;

use vibe_rs::app::{App, Selection};
use vibe_rs::selection::{
    self, line_through, Fold, Folds, Granularity, Lines, Region, RegionId, ScrollTarget,
};

fn selection(lines: Option<Lines>) -> Selection {
    Selection {
        owner: RegionId::Main,
        anchor: (7, 4),
        head: (3, 2),
        pending_copy: false,
        edge_scroll: 0,
        scroll_target: ScrollTarget::Transcript,
        table_cell: None,
        lines,
        text: String::new(),
    }
}

/// A painted region whose rows 0-1 and 3-4 are each one line wrapped over two rows.
fn wrapped_region() -> App {
    let mut app = App::default();
    let area = Rect::new(0, 0, 20, 6);
    app.view.loading_selection_region = Region {
        area,
        top: 0,
        ..Region::default()
    };
    let fold = Fold::hung(Some(1), 0).expect("a gap folds");
    app.view.loading_selection_folds = Folds {
        x: 0,
        rows: vec![(1, fold), (4, fold)],
    };
    app
}

fn triple_click(app: &mut App, at: (u16, u16)) {
    for _ in 0..3 {
        selection::release(app);
        selection::press_owned(app, at, RegionId::Loading);
    }
}

fn lines(app: &App) -> Option<Lines> {
    app.selection
        .region
        .as_ref()
        .and_then(|selection| selection.lines)
}

#[test]
fn a_line_runs_up_and_down_through_the_rows_that_continue_it() {
    let continues = |row: i32| [3, 4, 5].contains(&row);
    assert_eq!(line_through(4, continues), (2, 5));
    assert_eq!(line_through(2, continues), (2, 5));
    assert_eq!(line_through(7, continues), (7, 7));
}

#[test]
fn a_selection_without_lines_flows_between_its_own_points() {
    assert_eq!(selection(None).endpoints(), ((7, 4), (3, 2)));
}

#[test]
fn a_paragraph_selection_flows_from_its_first_line_start_to_its_last_line_end() {
    let lines = Lines {
        anchor: (3, 5),
        head: (1, 2),
    };
    assert_eq!(selection(Some(lines)).endpoints(), ((0, 1), (u16::MAX, 5)));
}

#[test]
fn lines_follow_rows_removed_above_even_past_the_top() {
    let mut lines = Lines {
        anchor: (3, 5),
        head: (1, 2),
    };
    lines.shift(-2);
    assert_eq!(
        lines,
        Lines {
            anchor: (1, 3),
            head: (-1, 0)
        }
    );
}

#[test]
fn a_triple_click_on_a_wrapped_row_covers_its_whole_line() {
    let mut app = wrapped_region();
    triple_click(&mut app, (2, 1));
    assert_eq!(app.selection.granularity, Granularity::Paragraph);
    let line = (0, 1);
    assert_eq!(
        lines(&app),
        Some(Lines {
            anchor: line,
            head: line
        })
    );
}

#[test]
fn a_paragraph_drag_takes_the_line_under_the_head_and_returns_to_the_anchor_line() {
    let mut app = wrapped_region();
    triple_click(&mut app, (2, 0));
    selection::drag(&mut app, (2, 4));
    let expected = Lines {
        anchor: (0, 1),
        head: (3, 4),
    };
    assert_eq!(lines(&app), Some(expected));
    selection::drag(&mut app, (2, 1));
    let back = Lines {
        anchor: (0, 1),
        head: (0, 1),
    };
    assert_eq!(lines(&app), Some(back));
    selection::drag(&mut app, (2, 2));
    let single = Lines {
        anchor: (0, 1),
        head: (2, 2),
    };
    assert_eq!(lines(&app), Some(single));
}

#[test]
fn a_word_gesture_keeps_its_own_rows() {
    let mut app = wrapped_region();
    selection::press_owned(&mut app, (2, 1), RegionId::Loading);
    selection::release(&mut app);
    selection::press_owned(&mut app, (2, 1), RegionId::Loading);
    assert_eq!(app.selection.granularity, Granularity::Word);
    assert_eq!(lines(&app), None);
}

#[test]
fn a_paragraph_selection_stays_while_rows_of_its_line_remain() {
    let mut app = App::default();
    let mut paragraph = selection(Some(Lines {
        anchor: (0, 2),
        head: (0, 2),
    }));
    paragraph.anchor = (5, 0);
    paragraph.head = (5, 0);
    app.selection.region = Some(paragraph);
    selection::shift(&mut app, RegionId::Main, -1);
    let kept = app
        .selection
        .region
        .as_ref()
        .expect("the line's last rows remain");
    assert_eq!(kept.endpoints().1, (u16::MAX, 1));
    selection::shift(&mut app, RegionId::Main, -2);
    assert!(app.selection.region.is_none(), "the whole line went away");
}
