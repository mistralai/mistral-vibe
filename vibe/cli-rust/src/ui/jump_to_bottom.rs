//! The jump-to-bottom chip shown over a scrolled-up transcript, with the key that jumps there when one does.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::{hint_line, theme};
use crate::app::App;
use crate::mouse::{self, MouseTarget};

const LABEL: &str = " ↓ Jump to bottom ";

/// Paint the chip centered on the last row of the transcript `area`, gutter excluded, while it is scrolled up.
/// Hidden without mouse capture: no click would reach it.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let area = Rect {
        width: area.width.saturating_sub(super::transcript::GUTTER),
        ..area
    };
    let clickable =
        crate::terminal::captures_mouse(app.session.startup_config.enable_mouse_capture);
    let label = LABEL.width() as u16;
    if !clickable || app.view.scroll_target == 0 || area.height < 2 || area.width < label + 2 {
        return;
    }
    // The key joins the label only when it would reach the conversation and fits.
    let key = crate::transcript_keys::jump_key(app)
        .map(|key| format!("{key} "))
        .filter(|key| area.width >= label + key.width() as u16 + 2)
        .unwrap_or_default();
    let width = label + key.width() as u16;
    let chip = Rect {
        x: area.x + (area.width - width) / 2,
        y: area.bottom() - 1,
        width,
        height: 1,
    };
    // Drop the modifiers of the cells underneath (dim table rows, bold headings).
    let style = Style::default()
        .fg(theme::foreground())
        .bg(theme::chip_background())
        .remove_modifier(Modifier::all());
    let buf = f.buffer_mut();
    buf.set_string(chip.x, chip.y, LABEL, style);
    buf.set_string(
        chip.x + label,
        chip.y,
        key,
        style.patch(hint_line::key_style()),
    );
    app.view
        .selection_chrome
        .push((chip.y, chip.x, chip.right() - 1));
    mouse::register_region(app, chip, MouseTarget::JumpToBottom);
}
