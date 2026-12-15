//! Shared side-by-side Organization | Workspace renderer with narrow single-pane fallback.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use crate::option_list::{MultiAction, OptionList};
use crate::setup::auth::tenant_picker::{PickerPane, PickerRow, TenantPicker, SPLIT_MIN_WIDTH};
use crate::ui::{list_cursor, theme};
use crate::utils::text::ellipsize;

/// Number of header lines drawn above the scrollable rows (`Header` + `───`).
pub const PANE_HEADER_HEIGHT: u16 = 2;

/// Render the side-by-side split pane (when `area.width >= SPLIT_MIN_WIDTH`) or a single
/// focused pane on narrow terminals. Returns the visible row rects for hover/click targets.
pub fn draw_panes(picker: &mut TenantPicker, f: &mut Frame, area: Rect) -> Vec<Rect> {
    if area.height <= PANE_HEADER_HEIGHT || area.width < 8 {
        picker.org_pane_area = Rect::default();
        picker.ws_pane_area = Rect::default();
        picker.org_list.layout_rows(0, Rect::default());
        picker.ws_list.layout_rows(0, Rect::default());
        return Vec::new();
    }
    let org_rows = picker.org_rows();
    let ws_rows = picker.workspace_rows();
    let ws_empty = if !picker.ws_filter.is_empty() {
        "No matching workspaces."
    } else if org_rows.is_empty() {
        ""
    } else {
        "No workspaces."
    };
    let rows_y = area.y + PANE_HEADER_HEIGHT;
    let rows_h = area.height.saturating_sub(PANE_HEADER_HEIGHT);

    if area.width >= SPLIT_MIN_WIDTH && picker.can_focus_orgs() {
        let left_w = area.width.saturating_sub(3) / 2;
        let div_x = area.x + left_w;
        let right_x = div_x + 3;
        let right_w = area.right().saturating_sub(right_x);
        let org_focused = picker.focus == PickerPane::Organizations;
        let ws_focused = picker.focus == PickerPane::Workspaces;

        picker.org_pane_area = Rect::new(area.x, area.y, left_w, area.height);
        picker.ws_pane_area = Rect::new(right_x, area.y, right_w, area.height);

        let border = theme::on_bg::border();
        f.buffer_mut().set_string(
            area.x,
            area.y,
            ellipsize("Organizations", left_w as usize),
            header_style(org_focused),
        );
        f.buffer_mut().set_string(div_x + 1, area.y, "│", border);
        f.buffer_mut().set_string(
            right_x,
            area.y,
            ellipsize("Workspaces", right_w as usize),
            header_style(ws_focused),
        );

        let rule_y = area.y + 1;
        f.buffer_mut().set_string(
            area.x,
            rule_y,
            "─".repeat(left_w as usize + 1),
            rule_style(org_focused),
        );
        f.buffer_mut().set_string(div_x + 1, rule_y, "┼", border);
        f.buffer_mut().set_string(
            div_x + 2,
            rule_y,
            "─".repeat(right_w as usize + 1),
            rule_style(ws_focused),
        );

        for offset in 0..rows_h {
            f.buffer_mut()
                .set_string(div_x + 1, rows_y + offset, "│", border);
        }

        let left_area = Rect::new(area.x, rows_y, left_w, rows_h);
        let right_area = Rect::new(right_x, rows_y, right_w, rows_h);
        let mut rects = draw_pane_list(
            &mut picker.org_list,
            &org_rows,
            org_focused,
            "No matching organizations.",
            f,
            left_area,
        );
        rects.extend(draw_pane_list(
            &mut picker.ws_list,
            &ws_rows,
            ws_focused,
            ws_empty,
            f,
            right_area,
        ));
        return rects;
    }

    let list_area = Rect::new(area.x, rows_y, area.width, rows_h);
    let rule = "─".repeat(area.width as usize);
    f.buffer_mut()
        .set_string(area.x, area.y + 1, &rule, rule_style(true));
    match picker.focus {
        PickerPane::Organizations => {
            picker.org_pane_area = area;
            picker.ws_pane_area = Rect::default();
            picker.ws_list.layout_rows(0, Rect::default());
            f.buffer_mut().set_string(
                area.x,
                area.y,
                ellipsize("Organizations", area.width as usize),
                header_style(true),
            );
            draw_pane_list(
                &mut picker.org_list,
                &org_rows,
                true,
                "No matching organizations.",
                f,
                list_area,
            )
        }
        PickerPane::Workspaces => {
            picker.ws_pane_area = area;
            picker.org_pane_area = Rect::default();
            picker.org_list.layout_rows(0, Rect::default());
            let title = match picker.focused_org_name() {
                Some(org) => format!("Workspaces — {org}"),
                None => "Workspaces".to_owned(),
            };
            f.buffer_mut().set_string(
                area.x,
                area.y,
                ellipsize(&title, area.width as usize),
                header_style(true),
            );
            draw_pane_list(&mut picker.ws_list, &ws_rows, true, ws_empty, f, list_area)
        }
    }
}

fn header_style(focused: bool) -> Style {
    if focused {
        theme::on_bg::plain()
            .fg(theme::primary())
            .add_modifier(Modifier::BOLD)
    } else {
        theme::on_bg::muted()
    }
}

fn rule_style(focused: bool) -> Style {
    if focused {
        theme::on_bg::plain().fg(theme::primary())
    } else {
        theme::on_bg::border()
    }
}

fn draw_pane_list(
    list: &mut OptionList<MultiAction>,
    rows: &[PickerRow],
    focused: bool,
    empty_message: &str,
    f: &mut Frame,
    list_area: Rect,
) -> Vec<Rect> {
    if list_area.height == 0 || list_area.width == 0 {
        list.layout_rows(rows.len(), list_area);
        return Vec::new();
    }
    if rows.is_empty() {
        list.layout_rows(0, list_area);
        if !empty_message.is_empty() {
            f.buffer_mut().set_string(
                list_area.x,
                list_area.y,
                ellipsize(empty_message, list_area.width as usize),
                theme::on_bg::muted(),
            );
        }
        return Vec::new();
    }
    list.layout_rows(rows.len(), list_area);
    let selected = list.selected();
    let scroll = list.scroll();
    let mut rects = Vec::new();
    for (offset, item) in rows
        .iter()
        .skip(scroll)
        .take(list_area.height as usize)
        .enumerate()
    {
        let index = scroll + offset;
        let row = Rect::new(list_area.x, list_area.y + offset as u16, list_area.width, 1);
        rects.push(row);
        let is_selected = index == selected;
        let (prefix_style, text_style, dim_style) = if focused && is_selected {
            list_cursor::paint(f, row);
            let (text, dim) = list_cursor::styles_on(true, theme::background());
            (text, text, dim)
        } else if !focused && is_selected {
            let text = theme::on_bg::plain()
                .fg(theme::foreground())
                .add_modifier(Modifier::BOLD);
            (text, text, theme::on_bg::muted())
        } else if focused {
            let (text, dim) = list_cursor::styles_on(false, theme::background());
            (text, text, dim)
        } else {
            let muted = theme::on_bg::muted();
            (muted, muted, muted)
        };
        let prefix = if is_selected { "> " } else { "  " };
        let prefix_w = 2usize.min(row.width as usize);
        f.buffer_mut()
            .set_string(row.x, row.y, &prefix[..prefix_w], prefix_style);
        let content_x = row.x.saturating_add(prefix_w as u16);
        let content_w = (row.width as usize).saturating_sub(prefix_w);
        if content_w == 0 {
            continue;
        }
        let detail_text = item.detail.as_deref().map(|d| format!(" {d}"));
        let detail_w = detail_text.as_deref().map_or(0, UnicodeWidthStr::width);
        if let Some(detail) = detail_text.as_deref().filter(|_| content_w > detail_w + 2) {
            let label = ellipsize(&item.label, content_w - detail_w);
            let label_cols = label.width() as u16;
            f.buffer_mut()
                .set_string(content_x, row.y, &label, text_style);
            let detail_x = content_x.saturating_add(label_cols);
            let rem = row.right().saturating_sub(detail_x) as usize;
            if rem > 0 {
                f.buffer_mut()
                    .set_string(detail_x, row.y, ellipsize(detail, rem), dim_style);
            }
        } else {
            let label = ellipsize(&item.label, content_w);
            f.buffer_mut()
                .set_string(content_x, row.y, &label, text_style);
        }
    }
    rects
}
