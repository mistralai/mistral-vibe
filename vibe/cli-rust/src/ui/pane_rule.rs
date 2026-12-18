//! The thin rules between a full-screen page's panes, the same on every page.

use ratatui::style::Style;
use ratatui::Frame;

use super::theme;

pub fn style() -> Style {
    theme::dim(theme::border_blurred())
}

pub fn vertical(f: &mut Frame, x: u16, y: u16, height: u16) {
    for row in y..y.saturating_add(height) {
        f.buffer_mut().set_string(x, row, "│", style());
    }
}

pub fn horizontal(f: &mut Frame, x: u16, y: u16, width: u16) {
    f.buffer_mut()
        .set_string(x, y, "─".repeat(width.into()), style());
}
