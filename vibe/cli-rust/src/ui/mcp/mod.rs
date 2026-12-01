//! `/mcp` browser bottom-app: title, source/tool option list, shortcut hint.

pub(crate) mod layout;

use ratatui::layout::Rect;
use ratatui::Frame;

use super::browser_box::{self, GUTTER, SCROLLBAR_GUTTER};
use super::theme::on_bg;
use super::visual_lines::VisualLine;
use super::{hint_line, popup_box, search_field};
use crate::app::App;
use crate::mcp::{help_text, rows};
use crate::mouse::MouseTarget;

/// Draw the whole screen with the browser replacing the input box.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let lines = visual_lines(app, area);
    let extra = hint_line::extra(&help_text(app), area.width);
    let height = box_height(app, lines.len(), area.height) + extra;
    let kind = super::bottom_app::Kind::Mcp;
    super::bottom_app::draw(app, f, area, height, kind, |app, f, area| {
        draw_box(app, f, area, &lines)
    });
}

/// Lay the rows out, reserving the scrollbar gutter once they overflow.
fn visual_lines(app: &App, area: Rect) -> Vec<VisualLine> {
    let rows = rows::rows(&app.mcp);
    let selected = app.mcp.list.selected();
    let visible = area.height as usize / 2;
    browser_box::fit(area.width, visible, |width| {
        layout::lines(&rows, selected, width)
    })
}

/// Total box height: 2 borders + header + options + help.
fn box_height(app: &App, total: usize, area_height: u16) -> u16 {
    visible_lines(total, area_height) as u16 + header_height(app) + 3
}

/// Rows above the option list. The title always, plus the search row and the
/// blank its `margin-bottom` leaves while the view has something to search.
fn header_height(app: &App) -> u16 {
    if crate::mcp::detail::searchable(&app.mcp) {
        3
    } else {
        1
    }
}

/// Visible option lines: `min(count, 50vh)`.
fn visible_lines(total: usize, area_height: u16) -> usize {
    (area_height as usize / 2).min(total)
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect, lines: &[VisualLine]) {
    if area.height < 5 {
        return;
    }
    popup_box::frame(f, area, on_bg::border());
    popup_box::title(f, area, &rows::title(&app.mcp));
    let header = header_height(app);
    let target = MouseTarget::Mcp;
    if header > 1 {
        let placeholder = if app.mcp.viewing_name.is_some() {
            "Search tools by name or description"
        } else {
            "Search servers and connectors"
        };
        let field = crate::mcp::search::field;
        search_field::draw_under_title(app, f, area, field, placeholder, target);
    }
    let help = help_text(app);
    let visible =
        area.height
            .saturating_sub(header + 3 + hint_line::extra(&help, area.width)) as usize;
    let top = area.y + 1 + header;
    let overflows = lines.len() > visible;
    let list_area = Rect::new(
        area.x + 1,
        top,
        area.width.saturating_sub(2),
        visible as u16,
    );
    let options: Vec<_> = lines.iter().map(|line| line.option).collect();
    let gutter = if overflows { SCROLLBAR_GUTTER } else { GUTTER };
    let rows = Rect::new(
        area.x + 3,
        top,
        area.width.saturating_sub(gutter),
        visible as u16,
    );
    let offset = app.mcp.list.layout(&options, rows);
    crate::mouse::register_region(app, list_area, target);
    browser_box::draw_lines(app, f, area, rows, lines, offset, target);
    hint_line::draw_footer(f, area, &help);
}

#[cfg(test)]
mod tests;
