//! Pre-styled `(text, style)` runs drawn left to right along one row.

use ratatui::layout::Rect;
use ratatui::style::{Color, Style};
use ratatui::Frame;

use super::list_cursor;

/// Draw `runs` from `x` on row `y`, clipped at column `right`; returns the column after the last.
pub(crate) fn draw(f: &mut Frame, x: u16, y: u16, right: u16, runs: &[(String, Style)]) -> u16 {
    let mut x = x;
    for (text, style) in runs {
        let room = right.saturating_sub(x) as usize;
        x = f.buffer_mut().set_stringn(x, y, text, room, *style).0;
    }
    x
}

/// A pre-styled row across `row`: the full-width bar on a cursor row, runs without a background on `bg`.
pub(crate) fn draw_row(f: &mut Frame, row: Rect, runs: &[(String, Style)], bg: Color) {
    if list_cursor::is_bar(runs) {
        list_cursor::paint(f, row);
    }
    let mut x = row.x;
    for (text, style) in runs {
        let style = style.bg.map_or(style.bg(bg), |_| *style);
        let room = row.right().saturating_sub(x) as usize;
        x = f.buffer_mut().set_stringn(x, row.y, text, room, style).0;
    }
}
