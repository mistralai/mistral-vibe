//! The bordered box most bottom apps draw: cleared, filled, framed and titled.

use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::widgets::{Block, Borders, Clear};
use ratatui::Frame;

use super::theme::on_bg;

/// Clear `area`, fill its background and frame it in `border`.
pub(crate) fn frame(f: &mut Frame, area: Rect, border: Style) {
    f.render_widget(Clear, area);
    f.buffer_mut().set_style(area, on_bg::plain());
    let block = Block::default().borders(Borders::ALL).border_style(border);
    f.render_widget(block, area);
}

/// The box's bold title at (x+2, y+1), clipped inside the border; returns the column after it.
pub(crate) fn title(f: &mut Frame, area: Rect, text: &str) -> u16 {
    let width = area.width.saturating_sub(4) as usize;
    let buffer = f.buffer_mut();
    buffer
        .set_stringn(area.x + 2, area.y + 1, text, width, on_bg::title())
        .0
}
