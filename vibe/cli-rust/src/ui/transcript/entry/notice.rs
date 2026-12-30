//! Notice entry rendering: side-channel signals that act on detail kind.

use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use super::bordered::inset_prefix;
use crate::goal::format::{self, NoticeTone};
use crate::selection::{fold, Fold};
use crate::server::{NoticeDetail, NoticeEntry};
use crate::ui::markdown::{self, LinkedLines, Sc};
use crate::ui::theme;

/// Notices are side-channel signals, not transcript content: each detail kind
/// is acted on and renders nothing, except a completed hook with output which
/// mounts a hook message line inside the run's container, and a goal notice,
/// which paints its wrapped line where the goal changed or worked. A fired scheduled
/// loop annotates its user prompt instead. Client-owned notices (app-server
/// crash, failed suspend) render their message directly. A goal start the
/// rewind panel highlights is reversed, like a highlighted prompt.
pub(super) fn push_notice(
    lines: &mut LinkedLines,
    notice: &NoticeEntry,
    width: u16,
    (local, selected): (bool, bool),
    grouped: bool,
) {
    if let Some(detail) = notice.detail.as_ref() {
        match detail.kind.as_deref() {
            Some("hook_completed") => return push_hook_message(lines, detail, width, grouped),
            Some("goal") if !local => {
                return push_goal(lines, detail, &notice.message, width, selected)
            }
            _ => {}
        }
    }
    // Only client-owned notices (app-server crash, failed suspend) render their
    // message. Server notices mount nothing unless handled above (e.g.
    // `session_title_updated` only updates the title).
    if !local {
        return;
    }
    let color = match notice.level.as_str() {
        "error" => theme::error(),
        _ => theme::warning(),
    };
    lines.push(Line::from(vec![
        inset_prefix(theme::text(color)),
        Span::styled(notice.message.to_string(), theme::text(color)),
    ]));
}

/// A goal notice: glyph and label in the tone's color, then an objective (muted)
/// or counters (dim foreground), wrapped under the label.
fn push_goal(
    lines: &mut LinkedLines,
    detail: &NoticeDetail,
    message: &str,
    width: u16,
    selected: bool,
) {
    let (glyph, tone, parts) = format::notice_parts(detail, message);
    let color = match tone {
        NoticeTone::Accent => theme::primary(),
        NoticeTone::Success => theme::success(),
        NoticeTone::Warning => theme::warning(),
    };
    let objective = detail.objective.as_deref();
    let mut chars: Vec<Sc> = Vec::new();
    let reverse = |style: Style| match selected {
        true => style.add_modifier(Modifier::REVERSED),
        false => style,
    };
    let mut push =
        |text: &str, style| chars.extend(text.chars().map(|c| (c, reverse(style), None)));
    for (index, part) in parts.iter().enumerate() {
        // The objective keeps its line breaks, as in the `/goal` panel.
        let (style, part) = if Some(part.as_str()) == objective {
            let text = crate::utils::text::multi_line(part).replace('\t', " ");
            (theme::muted_style(), text.trim().to_owned())
        } else {
            let text = crate::utils::text::single_line(part);
            (theme::dim(theme::foreground()), text)
        };
        if index == 0 {
            push(&part, theme::text(color));
            continue;
        }
        push(" · ", theme::muted_style());
        push(&part, style);
    }
    let glyph = format!("{glyph} ");
    let indent = glyph.width();
    let wrap = usize::from(width).saturating_sub(indent);
    let mut rows = LinkedLines::default();
    for (row, gap) in markdown::wrap_chars_folded(&chars, wrap) {
        rows.push_row(Vec::new(), &row);
        rows.fold_last(Fold::hung(gap, 0));
    }
    // A stop's reason starts its own row under the counts.
    if let Some(reason) = format::notice_reason(detail, message) {
        let style = reverse(theme::muted_style());
        let reason: Vec<Sc> = reason.chars().map(|c| (c, style, None)).collect();
        for (row, gap) in markdown::wrap_chars_folded(&reason, wrap) {
            rows.push_row(Vec::new(), &row);
            rows.fold_last(Fold::hung(gap, 0));
        }
    }
    rows.prefix(|index| match index {
        0 => Span::styled(glyph.clone(), theme::text(color)),
        _ => Span::raw(" ".repeat(indent)),
    });
    lines.push_gap();
    lines.append(rows);
}

/// A hook message line: `{severity icon} [{hook_name}] {content}` — the
/// icon colored by `status` (default warning), the text muted and dim. Visibility
/// is gated by `is_hidden_hook_notice`, so a notice reaching here has both its
/// hook name and content set inside an open container.
fn push_hook_message(lines: &mut LinkedLines, detail: &NoticeDetail, width: u16, grouped: bool) {
    // A hook notice is a tool-group member: the line opening the group carries
    // the group's gap (a pre-tool line renders above its tool row).
    if !grouped {
        lines.push_gap();
    }
    // The pre-tool container gives the line no margin of its own.
    lines.append(hook_rows(detail, width));
}

/// The rows of one hook line, wrapped to `width`, without a gap.
pub(super) fn hook_rows(detail: &NoticeDetail, width: u16) -> LinkedLines {
    let mut lines = LinkedLines::default();
    let (Some(hook_name), Some(content)) = (detail.hook_name.as_deref(), detail.content.as_deref())
    else {
        return lines;
    };
    let (icon, color) = match detail.status.as_deref() {
        Some("ok") => ("✓", theme::success()),
        Some("error") => ("✗", theme::error()),
        _ => ("⚠", theme::warning()),
    };
    let body = format!("[{hook_name}] {content}");
    let body_width = width.saturating_sub(2) as usize;
    // `.hook-system-content`: `max-height: 3; overflow: hidden`, wrapping inside
    // the icon column's two cells.
    let rows: Vec<_> = fold::wrap_hard(&body, body_width)
        .into_iter()
        .take(3)
        .collect();
    let style = theme::muted_style();
    for (index, (row, gap)) in rows.into_iter().enumerate() {
        let lead = if index == 0 {
            vec![Span::styled(icon, theme::text(color)), Span::raw(" ")]
        } else {
            vec![Span::raw("  ")]
        };
        let line = Line::from([lead, vec![Span::styled(row, style)]].concat());
        lines.push_folded(line, Fold::hung(gap, 2));
    }
    lines
}
