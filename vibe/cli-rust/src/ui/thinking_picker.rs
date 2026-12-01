//! `/thinking` picker bottom-app: a bordered box with a title, the thinking-level
//! option list (`›` on the current level), and a hint.

use ratatui::layout::Rect;
use ratatui::Frame;

use super::theme::on_bg;
use super::{hint_line, list_cursor, popup_box};
use crate::app::App;
use crate::config_write::Scope;
use crate::hints::{self, action, key, Hint};
use crate::utils::text::capitalize;

/// Draw the whole screen with the picker replacing the input box.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let kind = super::bottom_app::Kind::Thinking;
    let height = box_height(app) + hint_line::extra(hints(app), area.width);
    super::bottom_app::draw(app, f, area, height, kind, draw_box);
}

fn box_height(app: &App) -> u16 {
    app.thinking_picker.levels.len() as u16 + 5
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect) {
    if area.height < 5 {
        return;
    }
    popup_box::frame(f, area, on_bg::border());
    popup_box::title(f, area, "Select Thinking Level");
    let (bx, by, w, h) = (area.x, area.y, area.width, area.height);
    let top = by + 2;
    let rows = app.thinking_picker.levels.len();
    let visible = (rows as u16).min(h.saturating_sub(5 + hint_line::extra(hints(app), w)));
    let options = Rect::new(bx + 3, top, w.saturating_sub(6), visible);
    app.thinking_picker.list.layout_rows(rows, options);
    let list_area = Rect::new(bx + 1, top, w.saturating_sub(2), visible);
    crate::mouse::register_region(app, list_area, crate::mouse::MouseTarget::ThinkingPicker);
    for (row, i) in (0..rows).enumerate() {
        draw_option(app, f, bx, top + row as u16, w, i);
    }
    hint_line::draw_footer(f, area, hints(app));
}

/// After a session-only model pick, Enter keeps the level for the session too.
const SESSION_HINTS: &[Hint] = &[
    hints::NAVIGATE,
    (key::ENTER_S, action::SESSION_ONLY),
    hints::CANCEL,
];

fn hints(app: &App) -> &'static [Hint] {
    match crate::thinking_picker::enter_scope(app) {
        Scope::Saved => hint_line::PICK_HINTS,
        Scope::Session => SESSION_HINTS,
    }
}

fn draw_option(app: &App, f: &mut Frame, bx: u16, y: u16, w: u16, i: usize) {
    let is_hl = i == app.thinking_picker.list.selected();
    let current = crate::thinking_picker::is_current(app, i);
    let row = Rect::new(bx + 3, y, w.saturating_sub(6), 1);
    let (_, name_style, _) = list_cursor::marked_row(f, row, is_hl, current);
    let label = app.thinking_picker.levels[i].as_str();
    let display = capitalize(label);
    f.buffer_mut().set_string(bx + 5, y, display, name_style);
}
