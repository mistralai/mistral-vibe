//! Tool-approval bottom app.

mod detail;
mod header;

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::Paragraph;
use ratatui::Frame;

use super::theme::{self, on_bg};
use super::{list_cursor, popup_box, scrollbar};
use crate::app::App;
use crate::approval::ApprovalOption;
use crate::server::ApprovalDecisionType;
use crate::utils::text::wrap_hard;

const MAX_HEIGHT_RATIO: (u16, u16) = (7, 10);

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let mut max_height = (area.height * MAX_HEIGHT_RATIO.0 / MAX_HEIGHT_RATIO.1).max(2);
    if app
        .approval
        .active
        .as_ref()
        .is_some_and(|cb| cb.detail.effect.kind == "shell")
    {
        // Two borders, heading, command, four answers and two hint rows.
        max_height = max_height
            .max(10)
            .min(super::bottom_app::room_for_box(app, area, 1));
    }
    let can_draw_box = area.height >= 3 && max_height >= 3;
    let rows = rows(
        app,
        area.width.saturating_sub(4),
        max_height.saturating_sub(2),
        can_draw_box,
    );
    let box_height = (rows.lines.len() as u16 + 2).min(max_height);
    super::bottom_app::draw(
        app,
        f,
        area,
        box_height,
        super::bottom_app::Kind::Approval,
        |app, f, area| draw_box(app, f, area, rows),
    );
}

struct ApprovalRows {
    lines: Vec<Line<'static>>,
    detail_start: u16,
    detail_total: usize,
    detail_viewport: usize,
    detail_scroll: usize,
    options_start: u16,
    option_count: usize,
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect, rows: ApprovalRows) {
    if area.height < 3 {
        app.approval.list.layout_rows(0, Rect::default());
        return;
    }
    popup_box::frame(f, area, on_bg::border());
    let content = super::bottom_app::content(area);
    f.render_widget(Paragraph::new(rows.lines).style(on_bg::plain()), content);
    let options = Rect {
        y: content.y.saturating_add(rows.options_start),
        height: rows.option_count as u16,
        ..content
    };
    app.approval
        .list
        .layout_rows(rows.option_count, options.intersection(content));
    let detail = Rect {
        y: content.y.saturating_add(rows.detail_start),
        height: rows.detail_viewport as u16,
        ..content
    };
    let target = crate::mouse::MouseTarget::Approval;
    let x = content.right().saturating_sub(1);
    let (total, scroll) = (rows.detail_total, rows.detail_scroll);
    scrollbar::column(app, f, target, x, detail, total, scroll);
}

fn rows(app: &mut App, width: u16, max_rows: u16, can_draw_box: bool) -> ApprovalRows {
    let Some(callback) = app.approval.active.as_ref() else {
        return ApprovalRows {
            lines: Vec::new(),
            detail_start: 0,
            detail_total: 0,
            detail_viewport: 0,
            detail_scroll: 0,
            options_start: 0,
            option_count: 0,
        };
    };
    let mut options = crate::approval::options(&callback.detail);
    let detail = &callback.detail;
    let outside = detail.is_outside_default_scope();
    let read = detail.effect.kind == "file_read";
    let title = header::title(detail);
    let title_style = theme::text(theme::warning()).add_modifier(Modifier::BOLD);
    // Navigation mode over the box shows its own keys instead.
    let nav = crate::rail::nav::hints(app);
    let shell = &mut app.approval.shell;
    let mut help = header::help(shell, nav.as_deref(), width);
    let is_shell = detail.effect.kind == "shell";
    let compact = is_shell && max_rows as usize <= options.len() + help.len() + 3;
    let reserved = options.len() + help.len() + if compact { 0 } else { 2 };
    let title_limit = (max_rows as usize).saturating_sub(reserved + usize::from(is_shell));
    let mut title_rows = styled_title_rows(&title, width, title_limit, title_style);
    let heading_rows = title_rows.len();
    let mut available_below_title = (max_rows as usize).saturating_sub(title_rows.len() + reserved);
    let outside_header = detail::outside_header(detail, width);
    let effect = &callback.detail.effect;
    if effect.kind == "shell" && available_below_title > outside_header.len() + 1 {
        let description = effect
            .input
            .get("description")
            .and_then(|v| v.as_str())
            .unwrap_or_default();
        let summary = crate::utils::text::single_line(description);
        if !summary.is_empty() {
            available_below_title -= 1;
            title_rows.push(Line::styled(
                crate::utils::text::ellipsize(&summary, width.into()),
                theme::muted_style(),
            ));
        }
    }
    let has_resolved_path = callback.detail.resolved_path().is_some();
    let outside_blocked = outside
        && (!can_draw_box
            || !has_resolved_path
            || outside_header.is_empty()
            || available_below_title < outside_header.len() + usize::from(read));
    let shell_blocked = is_shell
        && (width < 3 || heading_rows == 0 || available_below_title <= outside_header.len());
    let review_visible = !outside_blocked && !shell_blocked;
    let prev_notice_visible = app.approval.review_visible;
    app.approval.review_visible = Some(review_visible);
    if prev_notice_visible.is_some() && prev_notice_visible != Some(review_visible) {
        app.approval.list.cancel();
    }
    let detail_capacity = if review_visible {
        available_below_title.saturating_sub(outside_header.len())
    } else {
        0
    };
    let same_detail = app.approval.detail_callback_id.as_deref()
        == Some(callback.address.callback_id.as_str())
        && app.approval.detail_width == width;
    if !same_detail {
        app.approval.detail_scroll = 0;
        shell.collapsed_scroll = 0;
        shell.collapsed_scrollbar = false;
    }
    let same_layout = same_detail && shell.expanded == app.approval.detail_expanded;
    let previous_scrollbar = same_detail
        && (same_layout || shell.expanded || shell.collapsed_scrollbar)
        && app.approval.detail_rows > app.approval.detail_viewport
        && app.approval.detail_viewport > 0;
    let known_total = same_layout.then_some(app.approval.detail_rows);
    let max_scroll = app.approval.detail_rows.saturating_sub(detail_capacity);
    let mut detail_scroll = app.approval.detail_scroll.min(max_scroll);
    let detail_width = width.saturating_sub(u16::from(previous_scrollbar));
    let mut detail_rows = if review_visible {
        detail::window(
            &callback.detail,
            app.approval.detail_preview.as_ref(),
            shell,
            detail_width,
            detail_scroll,
            detail_capacity,
            known_total,
        )
    } else {
        detail::Rows::default()
    };
    let scrollbar = detail_capacity > 0 && detail_rows.total > detail_capacity;
    let last = detail_rows.total.saturating_sub(detail_capacity);
    if review_visible && (scrollbar != previous_scrollbar || detail_scroll > last) {
        detail_scroll = detail_scroll.min(last);
        detail_rows = detail::window(
            &callback.detail,
            app.approval.detail_preview.as_ref(),
            shell,
            width.saturating_sub(u16::from(scrollbar)),
            detail_scroll,
            detail_capacity,
            None,
        );
    }
    let detail_viewport = detail_capacity.min(detail_rows.total);
    app.approval.detail_scroll = detail_scroll;
    app.approval.detail_rows = detail_rows.total;
    app.approval.detail_viewport = detail_viewport;
    app.approval.detail_callback_id = review_visible.then(|| callback.address.callback_id.clone());
    app.approval.detail_width = width;
    app.approval.detail_expanded = shell.expanded;
    if is_shell && scrollbar && !detail.required_permissions.is_empty() {
        let notice = header::notice(shell, width, heading_rows);
        let heading = styled_title_rows(notice, width, heading_rows, title_style);
        title_rows.splice(..heading_rows, heading);
    }
    if review_visible {
        title_rows.extend(outside_header);
    } else {
        options.retain(|option| option.decision == ApprovalDecisionType::Deny);
        if shell_blocked {
            help = super::hint_line::lines(
                &[(crate::hints::key::ESC, crate::hints::action::REJECT)],
                width,
            );
        }
        let short_reserved = options.len() + help.len() + if compact { 0 } else { 2 };
        let short_title_limit = (max_rows as usize).saturating_sub(short_reserved);
        let notice_text = if shell_blocked {
            "Enlarge terminal to review command, or Deny"
        } else if has_resolved_path {
            "Outside workspace — enlarge terminal to review path, or Deny"
        } else {
            "Outside workspace — resolved path missing; Deny only"
        };
        title_rows = styled_title_rows(notice_text, width, short_title_limit, title_style);
    }
    let detail_start = title_rows.len() as u16;
    title_rows.extend(detail_rows.lines);
    if !compact {
        title_rows.push(Line::default());
    }
    let options_start = title_rows.len() as u16;
    let option_count = options.len();
    let selected = if review_visible
        && (prev_notice_visible == Some(false) || (outside && prev_notice_visible.is_none()))
    {
        options
            .iter()
            .position(|option| option.decision == ApprovalDecisionType::Deny)
            .unwrap_or_else(|| option_count.saturating_sub(1))
    } else {
        app.approval
            .list
            .selected()
            .min(option_count.saturating_sub(1))
    };
    if app.approval.list.selected() != selected {
        app.approval.list.highlight(selected);
    }
    title_rows.extend(option_rows(options, selected, width));
    if !compact {
        title_rows.push(Line::default());
    }
    title_rows.extend(help);
    ApprovalRows {
        lines: title_rows,
        detail_start,
        detail_total: app.approval.detail_rows,
        detail_viewport,
        detail_scroll,
        options_start,
        option_count,
    }
}

fn styled_title_rows(text: &str, width: u16, limit: usize, style: Style) -> Vec<Line<'static>> {
    let text = crate::utils::text::ellipsize(text, usize::from(width).saturating_mul(limit));
    wrap_hard(&text, width as usize)
        .into_iter()
        .take(limit)
        .map(|row| Line::from(Span::styled(row, style)))
        .collect()
}

fn option_rows(
    options: Vec<ApprovalOption>,
    selected: usize,
    width: u16,
) -> impl Iterator<Item = Line<'static>> {
    options.into_iter().enumerate().map(move |(index, option)| {
        let text = format!("  {}. {}", index + 1, option.label);
        let text = crate::utils::text::ellipsize(&text, usize::from(width));
        if index == selected {
            let bar = list_cursor::padded(&text, usize::from(width));
            return Line::from(Span::styled(bar, list_cursor::style()));
        }
        let color = if option.decision == ApprovalDecisionType::Deny {
            theme::error()
        } else {
            theme::foreground()
        };
        Line::from(Span::styled(text, theme::text(color)))
    })
}
