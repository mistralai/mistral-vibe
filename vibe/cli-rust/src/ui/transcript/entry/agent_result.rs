//! A subagent Turn that ended without its answer: a row the user cannot miss.

use ratatui::text::{Line, Span};

use crate::selection::{fold, Fold};
use crate::server::{AgentResultEntry, AgentResultOutcome};
use crate::ui::markdown::LinkedLines;
use crate::ui::theme;

/// `✕ qa-tester failed: <error>` or `⚠ qa-tester stopped: <reason>`; a failure
/// adds a muted line saying the subagent keeps its work and the main agent can resume it.
pub(super) fn push_agent_result(lines: &mut LinkedLines, result: &AgentResultEntry, width: u16) {
    let (glyph, verb, color) = match result.outcome {
        AgentResultOutcome::Failed => ("✕", "failed", theme::error()),
        AgentResultOutcome::Cancelled => ("⚠", "stopped", theme::warning()),
        AgentResultOutcome::Completed | AgentResultOutcome::Unknown => return,
    };
    let name = result.agent_name();
    let headline = match result.message.as_deref().map(str::trim) {
        Some(message) if !message.is_empty() => format!("{name} {verb}: {message}"),
        _ => format!("{name} {verb}"),
    };
    let body_width = width.saturating_sub(2) as usize;
    lines.push_gap();
    let style = theme::text(color);
    for (index, (row, gap)) in fold::wrap_hard(&headline, body_width)
        .into_iter()
        .enumerate()
    {
        let lead = if index == 0 { glyph } else { " " };
        let line = Line::from(vec![
            Span::styled(format!("{lead} "), style),
            Span::styled(row, style),
        ]);
        lines.push_folded(line, Fold::hung(gap, 2));
    }
    // A stop is usually the user's own interrupt: it needs no recovery hint.
    if result.outcome != AgentResultOutcome::Failed {
        return;
    }
    let hint = format!("{name} keeps its work so far. Ask the main agent to resume it.");
    for (row, gap) in fold::wrap_hard(&hint, body_width) {
        let line = Line::from(vec![
            Span::raw("  "),
            Span::styled(row, theme::muted_style()),
        ]);
        lines.push_folded(line, Fold::hung(gap, 2));
    }
}
