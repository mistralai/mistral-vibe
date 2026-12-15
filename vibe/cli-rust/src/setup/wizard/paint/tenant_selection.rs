//! Full-screen ratatui renderer for the wizard's side-by-side Organization | Workspace picker.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;

use crate::app::App;
use crate::mouse::{self, MouseTarget};
use crate::setup::wizard::OnboardingState;
use crate::ui::tenant_picker::PANE_HEADER_HEIGHT;
use crate::ui::{hint_line, tenant_picker, theme};

const PANEL_WIDTH: u16 = 70;

pub(super) fn draw(
    app: &mut App,
    wizard: &mut OnboardingState,
    f: &mut Frame,
    area: Rect,
    chat_frame: &str,
) {
    let panel_w = PANEL_WIDTH.min(area.width);
    let panel_x = area.x + area.width.saturating_sub(panel_w) / 2;
    let x = panel_x + 2;
    let width = panel_w.saturating_sub(2);
    if width < 8 || area.height < 10 {
        super::draw_too_small(f, area);
        return;
    }

    let visible = wizard.tenant_picker.visible_rows() as u16;
    let panes_wanted = PANE_HEADER_HEIGHT + visible;
    let hints = wizard.tenant_picker.hints();
    let hint_h = hint_line::height(&hints, width).max(1);
    let error_lines: Vec<String> = wizard
        .tenant_picker
        .error
        .as_deref()
        .map(|msg| crate::utils::text::wrap_hard(msg, width as usize))
        .unwrap_or_default();
    let error_h = if error_lines.is_empty() {
        0
    } else {
        1 + error_lines.len() as u16
    };
    let mut cat_h: u16 = 3;
    // cat (3) + title (1) + subtitle (1) + blank (1) + filter (1) + blank (1) + panes + error + blank (1) + hint
    let needed = |cat: u16| cat + 6 + panes_wanted + error_h + hint_h;
    if needed(cat_h) > area.height {
        cat_h = 0;
    }
    let content_h = needed(cat_h).min(area.height);
    let mut y = area.y + area.height.saturating_sub(content_h) / 2;
    let bottom = area.bottom();

    if cat_h > 0 && y + 3 <= bottom {
        for (offset, line) in chat_frame.lines().enumerate() {
            f.buffer_mut().set_string(
                x,
                y + offset as u16,
                line,
                Style::default().fg(theme::foreground()),
            );
        }
        y += 3;
    }
    if y < bottom {
        f.buffer_mut().set_stringn(
            x,
            y,
            wizard.tenant_picker.title(),
            width as usize,
            Style::default()
                .fg(theme::fixed::ONBOARDING_TITLE)
                .add_modifier(Modifier::BOLD),
        );
        y += 1;
    }
    if y < bottom {
        f.buffer_mut().set_stringn(
            x,
            y,
            wizard.tenant_picker.subtitle(),
            width as usize,
            theme::muted_style(),
        );
        y += 2;
    }
    let hint_y = bottom.saturating_sub(hint_h);
    if y < hint_y {
        let (filter_text, is_placeholder) = wizard.tenant_picker.filter_prompt();
        let filter_style = if is_placeholder {
            theme::muted_style()
        } else {
            Style::default().fg(theme::foreground())
        };
        f.buffer_mut()
            .set_stringn(x, y, &filter_text, width as usize, filter_style);
        y += 2;
    }
    let avail = hint_y.saturating_sub(y).saturating_sub(error_h + 1);
    let panes_h = panes_wanted.min(avail);
    let panes_area = Rect::new(x, y, width, panes_h);
    let row_rects = tenant_picker::draw_panes(&mut wizard.tenant_picker, f, panes_area);
    if panes_h > 0 {
        mouse::register_region(app, panes_area, MouseTarget::OnboardingTenantList);
        for row_rect in row_rects {
            crate::setup::wizard::mouse::click_target(app, f, row_rect);
        }
    }
    y = y.saturating_add(panes_h);
    if !error_lines.is_empty() && y + 1 < hint_y {
        y += 1;
        let err_style = Style::default().fg(theme::error());
        for line in &error_lines {
            if y >= hint_y {
                break;
            }
            f.buffer_mut()
                .set_stringn(x, y, line, width as usize, err_style);
            y += 1;
        }
    }
    let footer_y = (y + 1).min(hint_y);
    if footer_y + hint_h <= bottom {
        hint_line::draw(f, Rect::new(x, footer_y, width, hint_h), &hints);
    }
}
