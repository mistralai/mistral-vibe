//! Message-entry rendering.

use std::sync::Arc;

use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};

use super::startup;
use super::status::{push_command_error, push_command_status, push_compact_status};
use super::user::{push_user, UserView};
use super::RenderedEntry;
use crate::selection::{fold, Fold};
use crate::server::MessageEntry;
use crate::transcript::TranscriptEntry;
use crate::ui::markdown::{self, LinkedLines};
use crate::ui::theme;

/// The per-frame state a message renders with.
#[derive(Clone, Copy)]
pub(super) struct MessageView {
    pub selected: bool,
    pub expanded: bool,
    /// A prompt's pastes shown in full, bit `i` for its `i`th.
    pub pastes: u64,
    /// `/raw`: an agent message shows its Markdown source.
    pub raw: bool,
}

pub(super) fn render(
    entry: &TranscriptEntry<'_>,
    message: &MessageEntry,
    width: u16,
    view: MessageView,
    pulse_frame: usize,
    cache: Option<&mut markdown::MarkdownCache>,
) -> RenderedEntry {
    let mut lines = LinkedLines::default();
    match message.role.as_str() {
        "user" | crate::side_question::QUESTION_ROLE => push_user(
            &mut lines,
            message,
            width,
            UserView::of(entry, view.selected, (view.expanded, view.pastes)),
        ),
        "assistant" if view.raw => {
            let build = || super::raw::lines(&message_text(message), width);
            let prepared = match cache {
                Some(cache) => cache.prepare_wrapped(
                    entry.index,
                    entry.rev,
                    width,
                    theme::active_index(),
                    build,
                ),
                None => Arc::new(markdown::PreparedMarkdown::from_wrapped(build(), width)),
            };
            return RenderedEntry::prepared(prepared, false);
        }
        "command_result" => push_command_result(&mut lines, &message_text(message), width, false),
        "agent_statistics" => push_command_result(&mut lines, &message_text(message), width, true),
        "command_status" => push_command_status(
            &mut lines,
            &message_text(message),
            width,
            "✓",
            theme::status_ready(),
        ),
        "command_warning" => push_command_status(
            &mut lines,
            &message_text(message),
            width,
            "⚠",
            theme::warning(),
        ),
        "command_error" => push_command_error(&mut lines, &message_text(message), width),
        "side_chat" | "side_chat_divider" => super::status::push_side_chat(
            &mut lines,
            &message_text(message),
            width,
            crate::side_question::row_thread(entry.id),
            message.role == "side_chat_divider",
        ),
        crate::side_question::INPUT_ROLE => {
            let blocks: Vec<&str> = message
                .content
                .iter()
                .filter_map(|content| match content {
                    crate::server::MessageContent::Text { text } => Some(text.as_str()),
                    _ => None,
                })
                .collect();
            super::status::push_side_input(
                &mut lines,
                &blocks,
                width,
                crate::side_question::input_thread(entry.id),
            )
        }
        "warning" => startup::push_warning(&mut lines, &message_text(message), width),
        "subagent_info" => {
            push_subagent_severity(&mut lines, &message_text(message), width, theme::success())
        }
        "subagent_error" => {
            push_subagent_severity(&mut lines, &message_text(message), width, theme::error())
        }
        "whats_new" => startup::push_whats_new(&mut lines, &message_text(message), width),
        "plan_offer" => startup::push_plan_offer(&mut lines, &message_text(message), width),
        "startup_notices" => {
            startup::push_startup_notices(&mut lines, &message_text(message), width)
        }
        "notice_warning" | "notice_error" => startup::push_notice_row(
            &mut lines,
            &message_text(message),
            width,
            message.role == "notice_error",
        ),
        "progress_status" => push_compact_status(
            &mut lines,
            &message_text(message),
            entry.entry.in_progress(),
            false,
            pulse_frame,
        ),
        _ => {
            let prepared = match cache {
                Some(cache) => {
                    cache.prepare(entry.index, entry.rev, width, theme::active_index(), || {
                        message_text(message)
                    })
                }
                None => Arc::new(markdown::prepare_uncached(&message_text(message), width)),
            };
            return RenderedEntry::prepared(prepared, message.role == "assistant");
        }
    }
    RenderedEntry::owned(lines)
}

pub(super) fn message_text(message: &MessageEntry) -> String {
    message.text("\n")
}

/// A content command's markdown, indented like an assistant reply with tight heading margins.
pub(super) fn push_command_result(
    lines: &mut LinkedLines,
    text: &str,
    width: u16,
    muted_emphasis: bool,
) {
    let mut body = markdown::command_result_linked(text, width);
    if muted_emphasis {
        body.restyle(mute_emphasis);
    }
    lines.append(body);
}

/// Statistics text: emphasis is secondary text, muted instead of italic.
fn mute_emphasis(span: &mut Span<'static>) {
    if span.style.add_modifier.contains(Modifier::ITALIC) {
        span.style = span
            .style
            .remove_modifier(Modifier::ITALIC)
            .patch(theme::muted_style());
    }
}

/// A user message with a severity: a heavy left border in the severity color,
/// the content colored the same, one blank row above, no prompt char and no
/// separator.
fn push_subagent_severity(
    lines: &mut LinkedLines,
    text: &str,
    width: u16,
    color: ratatui::style::Color,
) {
    lines.push_gap();
    let style = theme::text(color);
    let border = Style::default().fg(color);
    let body_width = (width.saturating_sub(3)) as usize;
    for (row, gap) in fold::wrap_hard(text, body_width) {
        let line = Line::from(vec![
            Span::styled("┃ ", border),
            Span::styled(row, style),
            Span::raw(" "),
        ]);
        lines.push_folded(line, Fold::hung(gap, 2));
    }
}

#[cfg(test)]
mod tests;
