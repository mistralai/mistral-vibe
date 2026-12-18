//! Tenant selection pane renderer for the OIDC migration bottom app.

use ratatui::layout::Rect;
use ratatui::Frame;

use crate::app::App;
use crate::mouse::{self, MouseTarget};
use crate::oidc_migration::Phase;
use crate::ui::tenant_picker::PANE_HEADER_HEIGHT;
use crate::ui::{bottom_app, hint_line, popup_box, tenant_picker, theme};
use crate::utils::text::wrap_hard;

pub(super) fn draw_select_tenant(app: &mut App, f: &mut Frame, area: Rect) {
    let inner = area.width.saturating_sub(4).max(1) as usize;
    let (title, visible_count, hints, filter_prompt, submitting, error_lines) =
        match &app.oidc_migration.phase {
            Phase::SelectTenant(view) => {
                let error_lines = view
                    .picker
                    .error
                    .as_deref()
                    .map(|msg| wrap_hard(msg, inner))
                    .unwrap_or_default();
                (
                    view.picker.title(),
                    view.picker.visible_rows(),
                    view.picker.hints(),
                    view.picker.filter_prompt(),
                    view.submitting,
                    error_lines,
                )
            }
            _ => return,
        };
    let extra = hint_line::extra(&hints, area.width);
    let panes_wanted = PANE_HEADER_HEIGHT as usize + visible_count;
    let error_h = if error_lines.is_empty() {
        0
    } else {
        1 + error_lines.len()
    };
    let height = (8 + panes_wanted + error_h) as u16 + extra;
    bottom_app::draw(
        app,
        f,
        area,
        height,
        bottom_app::Kind::OidcMigration,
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
                let (text, style) = if submitting {
                    ("Saving selection...".to_owned(), theme::on_bg::muted())
                } else if filter_prompt.1 {
                    (filter_prompt.0.clone(), theme::on_bg::muted())
                } else {
                    (
                        filter_prompt.0.clone(),
                        theme::on_bg::plain().fg(theme::foreground()),
                    )
                };
                f.buffer_mut()
                    .set_stringn(x, y, &text, width as usize, style);
            }
            let panes_y = y + 2;
            let avail = max_y.saturating_sub(panes_y).saturating_sub(error_h as u16);
            let panes_h = avail.min(panes_wanted as u16);
            let panes_area = Rect::new(x, panes_y, width, panes_h);
            if let Phase::SelectTenant(view) = &mut app.oidc_migration.phase {
                tenant_picker::draw_panes(&mut view.picker, f, panes_area);
            }
            if panes_h > 0 {
                mouse::register_region(app, panes_area, MouseTarget::OidcMigration);
            }
            if !error_lines.is_empty() {
                let err_start = panes_y.saturating_add(panes_h).saturating_add(1);
                let err_style = theme::on_bg::plain().fg(theme::error());
                for (err_y, line) in (err_start..max_y).zip(&error_lines) {
                    f.buffer_mut()
                        .set_stringn(x, err_y, line, width as usize, err_style);
                }
            }
            hint_line::draw_footer(f, box_area, &hints);
        },
    );
}
