//! Shared render helpers: `option_lines` tags and highlights, `scrollbar::column` only on overflow.

use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::Terminal;

use vibe_rs::app::App;
use vibe_rs::mouse::{self, MouseTarget};
use vibe_rs::ui::scrollbar;
use vibe_rs::ui::visual_lines::option_lines;

/// Rows of `(selectable, line count)`.
const ROWS: [(bool, usize); 3] = [(false, 1), (true, 2), (false, 1)];

fn lines(selected: usize) -> Vec<(Option<usize>, bool)> {
    let lay_out = |row: &(bool, usize), _| vec![vec![('x', Style::default())]; row.1];
    option_lines(&ROWS, selected, |row| row.0, lay_out)
        .into_iter()
        .map(|line| (line.option, line.highlighted))
        .collect()
}

#[test]
fn unselectable_rows_get_no_option() {
    let expected = [
        (None, false),
        (Some(1), true),
        (Some(1), true),
        (None, false),
    ];
    assert_eq!(lines(1), expected);
}

#[test]
fn a_selected_unselectable_row_is_not_highlighted() {
    assert!(lines(0).iter().all(|(_, highlighted)| !highlighted));
}

/// Draw a scrollbar for `total` lines beside 4 rows of a column pre-filled with `#`; the column's symbols.
fn column(app: &mut App, total: usize) -> Vec<String> {
    let mut terminal = Terminal::new(TestBackend::new(4, 4)).expect("terminal");
    let rows = Rect::new(0, 0, 3, 4);
    terminal
        .draw(|f| {
            for y in 0..4 {
                f.buffer_mut().set_string(3, y, "#", Style::default());
            }
            scrollbar::column(app, f, MouseTarget::Loops, 3, rows, total, 0);
        })
        .expect("draw");
    let buffer = terminal.backend().buffer();
    (0..4).map(|y| buffer[(3, y)].symbol().to_owned()).collect()
}

#[test]
fn a_column_that_fits_draws_and_registers_nothing() {
    let mut app = App::default();
    assert_eq!(column(&mut app, 4), ["#", "#", "#", "#"]);
    assert!(mouse::scrollbar_tracks(&app, Rect::new(0, 0, 4, 4)).is_empty());
}

#[test]
fn a_column_that_overflows_draws_and_registers_its_track() {
    let mut app = App::default();
    assert_ne!(column(&mut app, 8), ["#", "#", "#", "#"]);
    assert!(!mouse::scrollbar_tracks(&app, Rect::new(0, 0, 4, 4)).is_empty());
}
