//! `/org` (`/workspace`) bottom-app renderer: split-pane Organization | Workspace picker.

use ratatui::layout::Rect;
use ratatui::Frame;

use super::tenant_picker::PANE_HEADER_HEIGHT;
use super::{bottom_app, hint_line, popup_box, tenant_picker, theme};
use crate::app::App;
use crate::mouse::{self, MouseTarget};
use crate::org_picker;
use crate::utils::text::wrap_hard;

const FALLBACK_TITLE: &str = "Select Organization";

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    app.view.input_area = Rect::default();
    if app.org_picker.is_ready() {
        draw_picker(app, f, area);
    } else {
        draw_status(app, f, area);
    }
}

fn draw_status(app: &mut App, f: &mut Frame, area: Rect) {
    let inner = area.width.saturating_sub(4).max(1) as usize;
    let (message, is_error) = if app.org_picker.loading {
        (org_picker::LOADING_LABEL, false)
    } else if let Some(err) = app.org_picker.error.as_deref() {
        (err, true)
    } else {
        (org_picker::EMPTY_LABEL, false)
    };
    let msg_lines = wrap_hard(message, inner);
    let note_lines = env_note_lines(app, inner);
    let hints = org_picker::footer_hints(&app.org_picker);
    let extra = hint_line::extra(&hints, area.width);
    let note_h = if note_lines.is_empty() {
        0
    } else {
        1 + note_lines.len()
    };
    let height = (6 + msg_lines.len() + note_h) as u16 + extra;
    bottom_app::draw(
        app,
        f,
        area,
        height,
        bottom_app::Kind::Org,
        |_app, f, box_area| {
            if box_area.height < 6 || box_area.width < 8 {
                return;
            }
            popup_box::frame(f, box_area, theme::on_bg::border());
            popup_box::title(f, box_area, FALLBACK_TITLE);
            let x = box_area.x + 2;
            let width = box_area.width.saturating_sub(4) as usize;
            let max_y = box_area.bottom().saturating_sub(2 + extra);
            let style = if is_error {
                theme::on_bg::plain().fg(theme::error())
            } else {
                theme::on_bg::muted()
            };
            let mut y = box_area.y + 3;
            for line in &msg_lines {
                if y >= max_y {
                    break;
                }
                f.buffer_mut().set_stringn(x, y, line, width, style);
                y += 1;
            }
            draw_env_notes(f, x, y + 1, max_y, width, &note_lines);
            hint_line::draw_footer(f, box_area, &hints);
        },
    );
}

fn draw_picker(app: &mut App, f: &mut Frame, area: Rect) {
    let inner = area.width.saturating_sub(4).max(1) as usize;
    let title = app.org_picker.picker.title();
    let visible_count = app.org_picker.picker.visible_rows();
    let filter_prompt = app.org_picker.picker.filter_prompt();
    let hints = org_picker::footer_hints(&app.org_picker);
    let note_lines = env_note_lines(app, inner);
    let extra = hint_line::extra(&hints, area.width);
    let panes_wanted = PANE_HEADER_HEIGHT as usize + visible_count;
    let note_h = if note_lines.is_empty() {
        0
    } else {
        1 + note_lines.len()
    };
    let height = (8 + panes_wanted + note_h) as u16 + extra;
    bottom_app::draw(
        app,
        f,
        area,
        height,
        bottom_app::Kind::Org,
        |app, f, box_area| {
            if box_area.height < 6 || box_area.width < 8 {
                return;
            }
            popup_box::frame(f, box_area, theme::on_bg::border());
            popup_box::title(f, box_area, title);
            let x = box_area.x + 2;
            let width = box_area.width.saturating_sub(4);
            let max_y = box_area.bottom().saturating_sub(2 + extra);
            let y = box_area.y + 3;
            if y < max_y {
                let style = if filter_prompt.1 {
                    theme::on_bg::muted()
                } else {
                    theme::on_bg::plain().fg(theme::foreground())
                };
                f.buffer_mut()
                    .set_stringn(x, y, &filter_prompt.0, width as usize, style);
            }
            let panes_y = y + 2;
            let avail = max_y.saturating_sub(panes_y).saturating_sub(note_h as u16);
            let panes_h = avail.min(panes_wanted as u16);
            let panes_area = Rect::new(x, panes_y, width, panes_h);
            tenant_picker::draw_panes(&mut app.org_picker.picker, f, panes_area);
            if panes_h > 0 {
                mouse::register_region(app, panes_area, MouseTarget::OrgPicker);
            }
            if !note_lines.is_empty() {
                let note_start = panes_y.saturating_add(panes_h).saturating_add(1);
                draw_env_notes(f, x, note_start, max_y, width as usize, &note_lines);
            }
            hint_line::draw_footer(f, box_area, &hints);
        },
    );
}

fn env_note_lines(app: &App, width: usize) -> Vec<String> {
    org_picker::env_override_note(app.org_picker.env_override.as_ref())
        .map_or_else(Vec::new, |note| wrap_hard(&note, width))
}

fn draw_env_notes(f: &mut Frame, x: u16, start_y: u16, max_y: u16, width: usize, lines: &[String]) {
    let style = theme::on_bg::muted();
    for (y, line) in (start_y..max_y).zip(lines) {
        f.buffer_mut().set_stringn(x, y, line, width, style);
    }
}
