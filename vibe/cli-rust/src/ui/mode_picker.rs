//! The mode picker box: one row per approval policy, `›` on the running one and a muted `default` tag on the saved default.

use ratatui::layout::Rect;
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::theme::on_bg;
use super::{hint_line, list_cursor, popup_box};
use crate::app::App;
use crate::hints::Hint;

const TITLE: &str = "Select Mode";
const DEFAULT_TAG: &str = "default";

const HINTS: &[Hint] = hint_line::PICK_HINTS;

/// Draw the whole screen with the picker replacing the input box.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let kind = super::bottom_app::Kind::Mode;
    let height = app.agents.policies.len() as u16 + 5 + hint_line::extra(HINTS, area.width);
    super::bottom_app::draw(app, f, area, height, kind, draw_box);
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect) {
    if area.height < 5 {
        return;
    }
    popup_box::frame(f, area, on_bg::border());
    popup_box::title(f, area, TITLE);
    let top = area.y + 2;
    let rows = app.agents.policies.len();
    let room = area
        .height
        .saturating_sub(5 + hint_line::extra(HINTS, area.width));
    let visible = (rows as u16).min(room);
    let options = Rect::new(area.x + 3, top, area.width.saturating_sub(6), visible);
    app.mode_picker.list.layout_rows(rows, options);
    let list_area = Rect::new(area.x + 1, top, area.width.saturating_sub(2), visible);
    crate::mouse::register_region(app, list_area, crate::mouse::MouseTarget::ModePicker);
    let first = app.mode_picker.list.scroll();
    for (row, index) in (first..rows).take(visible.into()).enumerate() {
        draw_option(
            app,
            f,
            Rect {
                y: top + row as u16,
                height: 1,
                ..options
            },
            index,
        );
    }
    hint_line::draw_footer(f, area, HINTS);
}

fn draw_option(app: &App, f: &mut Frame, row: Rect, index: usize) {
    let highlighted = index == app.mode_picker.list.selected();
    let (current, default) = crate::mode_picker::marks(app, index);
    let (_, name_style, dim) = list_cursor::marked_row(f, row, highlighted, current);
    let buffer = f.buffer_mut();
    let policy = &app.agents.policies[index];
    let name = policy.display_name.to_lowercase();
    let x = row.x + 2;
    buffer.set_string(x, row.y, &name, name_style);
    let mut x = x + name.width() as u16;
    if default {
        buffer.set_string(x + 1, row.y, DEFAULT_TAG, dim);
        x += 1 + DEFAULT_TAG.width() as u16;
    }
    let room = row.right().saturating_sub(x + 2) as usize;
    if room > 0 && !policy.description.is_empty() {
        let text = crate::utils::text::ellipsize(&policy.description, room);
        buffer.set_string(x + 2, row.y, text, dim);
    }
}
