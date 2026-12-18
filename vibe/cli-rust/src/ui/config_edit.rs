//! `/config` editor: the highlighted setting's value, save target and layers, in the details pane.

mod control;
mod sections;

use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::widgets::{Clear, Paragraph};
use ratatui::Frame;

use super::theme;
use crate::app::App;
use crate::hints::Hint;
use crate::mouse::{register_region, MouseTarget};
pub use control::{offset_at, vertical_cursor};

/// Smaller than this, the editor asks for a larger terminal.
const MIN_WIDTH: u16 = 24;
const MIN_HEIGHT: u16 = 8;

/// Draw the editor over `area`; `crumb` names the list it hides when it takes the whole settings pane.
pub(super) fn draw(app: &mut App, f: &mut Frame, area: Rect, crumb: Option<&str>) {
    f.render_widget(Clear, area);
    f.buffer_mut()
        .set_style(area, Style::default().bg(theme::background()));
    register_region(app, area, MouseTarget::Blocked);
    if area.width < MIN_WIDTH || area.height < MIN_HEIGHT {
        draw_too_small(
            app,
            f,
            area,
            "Enlarge terminal to edit this setting. Esc cancel",
        );
        return;
    }
    let Some(edit) = app.config_screen.edit.as_ref() else {
        return;
    };
    let (natural, minimum) = control::heights(edit, area.width);
    let fits = |level: u8| {
        let (before, after, save_rows) = sections::build(app, edit, level, area.width, crumb);
        let room = area
            .height
            .saturating_sub((before.len() + after.len()) as u16);
        (before, after, save_rows, room)
    };
    let (before, after, save_rows, room) = (0..2)
        .map(fits)
        .find(|(_, _, _, room)| *room >= natural)
        .unwrap_or_else(|| fits(2));
    let targets = app.config_screen.targets.len();
    let control_height = room.clamp(minimum.min(natural), natural);
    // A control clamped up past the room clips or leaves no rows below: ask for a larger terminal.
    if room < minimum && before.len() as u16 + control_height >= area.height {
        draw_too_small(
            app,
            f,
            area,
            "Enlarge terminal to edit this setting. Esc cancel",
        );
        return;
    }
    let top = Rect {
        height: before.len() as u16,
        ..area
    };
    f.render_widget(Paragraph::new(before), top);
    let control = Rect::new(area.x, top.bottom(), area.width, control_height).intersection(area);
    control::draw(app, f, control);
    let bottom = Rect::new(
        area.x,
        control.bottom(),
        area.width,
        area.bottom().saturating_sub(control.bottom()),
    );
    f.render_widget(Paragraph::new(after), bottom);
    let Some(first) = save_rows else {
        return;
    };
    let rows =
        Rect::new(area.x, bottom.y + first as u16, area.width, targets as u16).intersection(bottom);
    if let Some(edit) = app.config_screen.edit.as_mut() {
        edit.targets.layout_rows(targets, rows);
        register_region(app, rows, MouseTarget::ConfigTargets);
    }
}

/// The footer keys while editing, for an editor `width` columns wide.
pub(super) fn hints(app: &App, width: u16) -> Vec<Hint> {
    let Some(edit) = app.config_screen.edit.as_ref() else {
        return Vec::new();
    };
    sections::hints(edit, control::locked_overflows(edit, width))
}

pub(in crate::ui) fn draw_too_small(app: &mut App, f: &mut Frame, area: Rect, text: &str) {
    f.render_widget(Clear, area);
    let style = Style::default()
        .fg(theme::foreground())
        .bg(theme::surface());
    f.render_widget(control::paragraph(text).style(style), area);
    register_region(app, area, MouseTarget::Blocked);
}
