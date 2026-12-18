//! Status rows: progress indicators, command outcomes and errors, and the client checkpoint message.

use std::cmp::Ordering;

use ratatui::style::Color;
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use super::super::super::markdown::{self, LinkedLines};
use super::super::super::{pulse, theme};
use crate::selection::{fold, Fold};
use crate::server::CheckpointEntry;
use crate::transcript::grouping::{
    compaction_failed, paints_compaction, paints_resumed, RELOCATION, SUMMARY,
};
use crate::utils::clean;

/// Columns the `✓`/`⚠`/`✕` marker and its pad take before the text.
const MARKER_WIDTH: u16 = 2;

/// A single status row — pulse
/// spinner while in progress, ✓ on success, ✕ on error. No border. A blank
/// line separates it from the preceding row.
pub(super) fn push_compact_status(
    lines: &mut LinkedLines,
    text: &str,
    in_progress: bool,
    failed: bool,
    pulse_frame: usize,
) {
    let (glyph, color) = if in_progress {
        (pulse::glyph(pulse_frame).to_string(), theme::foreground())
    } else if failed || text.starts_with("Error:") {
        ("✕".to_string(), theme::error())
    } else {
        ("✓".to_string(), theme::status_ready())
    };
    lines.push_gap();
    lines.push(Line::from(vec![
        Span::styled(format!("{glyph} "), theme::text(color)),
        Span::styled(text.to_string(), theme::text(theme::foreground())),
    ]));
}

/// A command outcome: `glyph` then the markdown body, extra lines aligned under the first.
pub(super) fn push_command_status(
    lines: &mut LinkedLines,
    text: &str,
    width: u16,
    glyph: &'static str,
    color: Color,
) {
    let mut body = markdown::status_linked(text, width.saturating_sub(MARKER_WIDTH));
    let first = body
        .lines()
        .iter()
        .position(|line| !markdown::is_blank_line(line))
        .unwrap_or_default();
    let marker = format!("{glyph} ");
    body.prefix(|index| match index.cmp(&first) {
        Ordering::Less => Span::raw(""),
        Ordering::Equal => Span::styled(marker.clone(), theme::text(color)),
        Ordering::Greater => Span::raw("  "),
    });
    lines.append(body);
}

/// A failure: `✕` in the error color, then the sanitized `Error:` text.
pub(super) fn push_command_error(lines: &mut LinkedLines, text: &str, width: u16) {
    let content = format!("Error: {}", clean::clean_output(text));
    let rows = fold::wrap_hard(&content, width.saturating_sub(MARKER_WIDTH) as usize);
    lines.push_gap();
    for (index, (row, gap)) in rows.into_iter().enumerate() {
        let marker = match index {
            0 => Span::styled("✕ ", theme::text(theme::error())),
            _ => Span::raw("  "),
        };
        let line = Line::from(vec![
            marker,
            Span::styled(row, theme::text(theme::foreground())),
        ]);
        lines.push_folded(line, Fold::hung(gap, MARKER_WIDTH));
    }
}

/// A client checkpoint and a resumed turn settle as a status message; a server
/// compaction paints as a compact status row; a move to another folder paints
/// as a status naming both folders; a summary paints as a row that unfolds its
/// summary; other server checkpoints paint nothing.
pub(super) fn push_checkpoint(
    lines: &mut LinkedLines,
    checkpoint: &CheckpointEntry,
    width: u16,
    (local, expanded): (bool, bool),
    in_progress: bool,
    pulse_frame: usize,
) {
    let message = checkpoint.message.as_deref().unwrap_or(&checkpoint.kind);
    if !local && checkpoint.kind == SUMMARY {
        let summary = checkpoint
            .details
            .get("summary")
            .and_then(|value| value.as_str());
        push_summary(lines, message, summary.unwrap_or_default(), expanded, width);
    } else if local || paints_resumed(checkpoint) {
        push_settled(lines, message);
    } else if checkpoint.kind == RELOCATION {
        // Markdown like a command's status row: the folders show as code.
        let text = relocation_text(checkpoint).unwrap_or_else(|| message.to_owned());
        push_command_status(lines, &text, width, "✓", theme::status_ready());
    } else if paints_compaction(checkpoint) {
        let failed = compaction_failed(checkpoint);
        push_compact_status(lines, message, in_progress, failed, pulse_frame);
    }
}

/// The `⏵ Conversation summarized` row; unfolded, the summary below it.
fn push_summary(lines: &mut LinkedLines, message: &str, summary: &str, expanded: bool, width: u16) {
    let style = theme::muted_style();
    lines.push_gap();
    lines.push(Line::from(vec![
        Span::styled(format!("{} ", super::expand_marker(expanded)), style),
        Span::styled(message.to_owned(), style),
    ]));
    if !expanded {
        return;
    }
    let body_width = width.saturating_sub(4) as usize;
    for line in summary.lines() {
        for (row, gap) in fold::wrap_hard(line, body_width) {
            let row = Line::from(Span::styled(format!("  {row}"), style));
            lines.push_folded(row, Fold::hung(gap, 2));
        }
    }
}

/// `Moved from ~/a to ~/b`, from the folders the checkpoint records.
fn relocation_text(checkpoint: &CheckpointEntry) -> Option<String> {
    let to = checkpoint.details.get("cwd")?.as_str()?;
    let from = checkpoint
        .details
        .get("previousCwd")
        .and_then(|from| from.as_str());
    Some(crate::commands::cd::moved_text(from, to))
}

/// A settled status message: the `✓` indicator then its text, whose extra lines
/// align under the first one.
fn push_settled(lines: &mut LinkedLines, message: &str) {
    lines.push_gap();
    for (index, text) in message.lines().enumerate() {
        let marker = if index == 0 { "✓ " } else { "  " };
        lines.push(Line::from(vec![
            Span::styled(marker, theme::text(theme::status_ready())),
            Span::styled(text.to_string(), theme::text(theme::foreground())),
        ]));
    }
}

#[cfg(test)]
mod tests;

/// A `/btw` row: folded `⏵` in the main chat, unfolded `⏷` as an open side chat's divider; a click toggles it.
pub(super) fn push_side_chat(
    lines: &mut LinkedLines,
    text: &str,
    width: u16,
    thread: Option<usize>,
    unfolded: bool,
) {
    let link = thread.map(|thread| lines.link(thread.to_string(), markdown::LinkKind::SideChat));
    let mark = theme::text(theme::primary()).add_modifier(ratatui::style::Modifier::BOLD);
    let body = theme::muted_style();
    let lead = format!("{} ", super::expand_marker(unfolded));
    // Cells, not chars: a wide character must not wrap the row out of its one clickable line.
    let room = usize::from(width).saturating_sub(lead.width() + "btw".width());
    let tail = crate::utils::text::ellipsize(&format!(" {text}"), room);
    let chars = lead.chars().map(|c| (c, body));
    let chars = chars.chain("btw".chars().map(|c| (c, mark)));
    let chars = chars.chain(tail.chars().map(|c| (c, body)));
    let row: Vec<markdown::Sc> = chars.map(|(c, style)| (c, style, link)).collect();
    lines.push_gap();
    lines.push_row(Vec::new(), &row);
}

const SIDE_INPUT_PLACEHOLDER: &str = "Ask a follow-up";

/// A `/btw` thread's input box: the draft between two rules, its caret and `Esc back` while it has the keyboard; a click focuses it.
pub(super) fn push_side_input(
    lines: &mut LinkedLines,
    blocks: &[&str],
    width: u16,
    thread: Option<usize>,
) {
    let (text, caret) = match blocks {
        [before, after] => (format!("{before}{after}"), Some(before.len())),
        _ => (blocks.concat(), None),
    };
    let link = thread.map(|thread| lines.link(thread.to_string(), markdown::LinkKind::SideInput));
    let rule = |width: usize| Span::styled("─".repeat(width), theme::border_style());
    let hint = match caret {
        Some(_) => crate::ui::composer_title::border_hint(&[crate::hints::BACK]).spans,
        None => Vec::new(),
    };
    let hint_width: usize = hint.iter().map(Span::width).sum();
    let mut bottom = vec![rule(usize::from(width).saturating_sub(hint_width))];
    bottom.extend(hint);
    let body = crate::ui::chat_input::inline_rows(&text, caret, width, SIDE_INPUT_PLACEHOLDER);
    lines.push_gap();
    let rows = std::iter::once(Line::from(rule(usize::from(width))))
        .chain(body)
        .chain(std::iter::once(Line::from(bottom)));
    for line in rows {
        let row: Vec<markdown::Sc> = line
            .spans
            .iter()
            .flat_map(|span| span.content.chars().map(move |c| (c, span.style, link)))
            .collect();
        lines.push_row(Vec::new(), &row);
    }
}
