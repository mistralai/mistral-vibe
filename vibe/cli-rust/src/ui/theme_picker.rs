//! `/theme` picker bottom-app: a bordered box with a title, the theme option
//! list (live-preview highlight, `›` on the current theme), and a hint.

use ratatui::layout::Rect;
use ratatui::Frame;

use super::theme::on_bg;
use super::{hint_line, list_cursor, popup_box, scrollbar};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::theme_picker::options;

/// Draw the whole screen with the picker replacing the input box; the chat
/// area shrinks to make room for the bottom-app.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let kind = super::bottom_app::Kind::Theme;
    let height = box_height(area.height) + hint_line::extra(HINTS, area.width);
    super::bottom_app::draw(app, f, area, height, kind, draw_box);
}

/// Visible option rows: at most half the screen height.
fn visible_rows(area_height: u16) -> usize {
    (area_height as usize / 2).min(options().len())
}

/// Total box height: 2 borders + title + options + margin-top + help.
fn box_height(area_height: u16) -> u16 {
    visible_rows(area_height) as u16 + 5
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect) {
    if area.height < 5 {
        return;
    }
    popup_box::frame(f, area, on_bg::border());
    popup_box::title(f, area, "Select Theme");
    let (bx, by, w, h) = (area.x, area.y, area.width, area.height);
    let visible = h.saturating_sub(5 + hint_line::extra(HINTS, w)) as usize;
    let top = by + 2;
    let opts = options();
    let total = opts.len();
    let list_area = Rect::new(bx + 1, top, w.saturating_sub(2), visible as u16);
    let options = Rect::new(bx + 3, top, w.saturating_sub(7), visible as u16);
    let offset = app.theme_picker.list.layout_rows(total, options);
    crate::mouse::register_region(app, list_area, crate::mouse::MouseTarget::ThemePicker);
    let current_opt = app.theme_picker.current;

    for (row, i) in (offset..total).take(visible).enumerate() {
        let y = top + row as u16;
        let is_hl = i == app.theme_picker.list.selected();
        let is_current = i == current_opt;
        // The bar spans the option text up to, but not including, the scrollbar gutter.
        let row = Rect::new(bx + 3, y, w.saturating_sub(7), 1);
        let (_, name_style, _) = list_cursor::marked_row(f, row, is_hl, is_current);
        f.buffer_mut().set_string(bx + 5, y, opts[i], name_style);
    }

    let target = crate::mouse::MouseTarget::ThemePicker;
    scrollbar::column(app, f, target, bx + w - 4, options, total, offset);

    hint_line::draw_footer(f, area, HINTS);
}

const HINTS: &[Hint] = &[(key::NAV, action::PREVIEW), hints::SELECT, hints::CANCEL];
