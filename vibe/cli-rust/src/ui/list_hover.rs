//! Textual's `option-list--option-hover`: a faint background under the click target the mouse is over.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::style::{Color, Modifier};
use ratatui::Frame;

use super::theme;
use crate::app::App;
use crate::hover::{self, Look};

/// Paint the hover of the click target under the mouse (`hover::at`).
pub(super) fn paint(app: &mut App, f: &mut Frame) {
    let Some(at) = app.view.mouse_position else {
        return;
    };
    let Some(hovered) = hover::at(app, at) else {
        return;
    };
    let buffer = f.buffer_mut();
    for row in hovered.rows {
        match hovered.look {
            Look::Tint => tint(buffer, row),
            Look::Button => paint_button(buffer, row),
            Look::Link => paint_link(buffer, row),
            Look::Rail => heavy_rail(buffer, row),
            Look::Own | Look::Caret => {}
        }
    }
}

/// A light rail cell `│` turned heavy `┃` and bold.
fn heavy_rail(buffer: &mut Buffer, area: Rect) {
    for position in area.intersection(buffer.area).positions() {
        let cell = &mut buffer[position];
        if cell.symbol() == "│" {
            cell.set_symbol("┃");
            cell.modifier.insert(Modifier::BOLD);
        }
    }
}

/// A hovered link keeps each cell's color, turns bold and underlined, over `theme::link_hover_bg`.
pub(crate) fn paint_link(buffer: &mut Buffer, area: Rect) {
    for position in area.intersection(buffer.area).positions() {
        let cell = &mut buffer[position];
        cell.modifier.insert(Modifier::BOLD | Modifier::UNDERLINED);
        cell.modifier.remove(Modifier::DIM);
        cell.set_bg(theme::link_hover_bg(cell.bg, cell.fg));
    }
}

/// The faint hover background alone, for a clickable area that is not the active one.
pub(crate) fn tint(buffer: &mut Buffer, area: Rect) {
    fill(buffer, area, theme::block_hover_bg);
}

/// Navigation mode's cursor block, which must stand apart from a user message's band.
pub(crate) fn nav_cursor(buffer: &mut Buffer, area: Rect) {
    fill(buffer, area, theme::user::nav_cursor_bg);
}

/// Repaint the cells of `area` that share its first cell's background with `hover` of it.
fn fill(buffer: &mut Buffer, area: Rect, hover: fn(Color) -> Color) {
    let area = area.intersection(buffer.area);
    if area.is_empty() {
        return;
    }
    let base = buffer[(area.x, area.y)].bg;
    let hover = hover(base);
    for position in area.positions() {
        let cell = &mut buffer[position];
        if cell.bg == base {
            cell.set_bg(hover);
        }
    }
}

/// Tint a hovered button and bold its text; a gauge track keeps its background, or takes the button's when it matches the tint.
pub(crate) fn paint_button(buffer: &mut Buffer, area: Rect) {
    let area = area.intersection(buffer.area);
    if area.is_empty() {
        return;
    }
    let base = buffer[(area.x, area.y)].bg;
    let hover = theme::block_hover_bg(base);
    for position in area.positions() {
        let cell = &mut buffer[position];
        if cell.bg == base {
            cell.set_bg(hover);
        } else if cell.bg == hover {
            cell.set_bg(base);
        }
        cell.modifier.insert(Modifier::BOLD);
        cell.modifier.remove(Modifier::DIM);
    }
}
