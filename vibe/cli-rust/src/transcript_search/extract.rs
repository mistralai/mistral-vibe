//! Extract searchable raw text segments from rendered transcript entries.

use std::sync::Arc;

use crate::server::{AgentResultOutcome, CheckpointEntry, EffectEntry, HistoryEntry, NoticeEntry};
use crate::transcript::grouping;
use crate::transcript::{split_loop_prompt, TranscriptEntry};
use crate::ui::markdown;
use crate::ui::transcript::{occurrences, unified_diff};
use crate::utils::clean::clean_output;

use super::index::{RawEntry, RawSegment, Source};

const DIFF_CONTEXT_LINES: usize = 2;

/// Extract raw searchable segments from one entry, skipping entries that paint no row.
pub(super) fn extract_raw(entry: &TranscriptEntry<'_>, raw: bool) -> Option<RawEntry> {
    if grouping::renders_nothing(entry.entry, entry.local) {
        return None;
    }
    let (source, segments) = match entry.entry {
        HistoryEntry::Message(message) if message.role == "user" => {
            let text = message.text("\n");
            if entry.fired_loop.is_some() {
                let (title, body) = split_loop_prompt(&text);
                (
                    Source::User,
                    vec![
                        seg(title.to_owned(), false, false),
                        seg(body.to_owned(), false, true),
                    ],
                )
            } else {
                (Source::User, vec![seg(text, false, false)])
            }
        }
        HistoryEntry::Message(message)
            if matches!(
                message.role.as_str(),
                "assistant" | "command_result" | "agent_statistics"
            ) =>
        {
            (
                Source::Assistant,
                vec![seg(message.text("\n"), !raw, false)],
            )
        }
        HistoryEntry::Message(message) => {
            (Source::Notice, vec![seg(message.text("\n"), false, false)])
        }
        HistoryEntry::Effect(effect) => (Source::Tool, effect_segments(effect, entry)),
        HistoryEntry::Reasoning(reasoning) => (
            Source::Thinking,
            vec![seg(reasoning.text.clone(), false, true)],
        ),
        HistoryEntry::Notice(notice) => {
            let text = notice_text(notice, entry.local)?;
            (Source::Notice, vec![seg(text, false, false)])
        }
        HistoryEntry::Checkpoint(checkpoint) => {
            let text = checkpoint_text(checkpoint)?;
            (Source::Notice, vec![seg(text, false, false)])
        }
        HistoryEntry::AgentResult(result) => {
            let text = agent_result_text(result)?;
            (Source::Notice, vec![seg(text, false, false)])
        }
        HistoryEntry::Interrupt(_) => (
            Source::Notice,
            vec![seg(
                "Interrupted · What should Vibe do instead?".to_owned(),
                false,
                false,
            )],
        ),
        HistoryEntry::Callback(_) | HistoryEntry::Unknown => return None,
    };
    let segments: Vec<RawSegment> = segments
        .into_iter()
        .filter(|segment| !segment.text.trim().is_empty())
        .collect();
    (!segments.is_empty()).then(|| RawEntry {
        entry_id: Arc::from(entry.id),
        entry_index: entry.index,
        source,
        segments,
    })
}

fn effect_segments(effect: &EffectEntry, entry: &TranscriptEntry<'_>) -> Vec<RawSegment> {
    let (verb, msg, suffix) = effect.summary();
    let header = [verb, msg, suffix]
        .into_iter()
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    let body = if let Some(edit) = effect.file_edit_output() {
        file_edit_text(&edit)
    } else {
        let lines = effect.body();
        if !lines.is_empty() {
            lines
                .iter()
                .map(|line| format!("{}{}", line.lead, line.text))
                .collect::<Vec<_>>()
                .join("\n")
        } else {
            entry.attached_output.map(clean_output).unwrap_or_default()
        }
    };
    vec![seg(header, false, false), seg(body, false, true)]
}

fn file_edit_text(output: &crate::server::FileEditEffectOutput) -> String {
    let mut out = Vec::new();
    for occurrence in occurrences(output) {
        let old: Vec<&str> = occurrence
            .old_lines
            .trim_end_matches('\n')
            .split('\n')
            .collect();
        let new: Vec<&str> = occurrence
            .new_lines
            .trim_end_matches('\n')
            .split('\n')
            .collect();
        for hunk in unified_diff(&old, &new, DIFF_CONTEXT_LINES) {
            for (_, code) in hunk.rows {
                out.push(code);
            }
        }
    }
    out.join("\n")
}

fn notice_text(notice: &NoticeEntry, local: bool) -> Option<String> {
    if let Some(detail) = notice.detail.as_ref() {
        match detail.kind.as_deref() {
            Some("hook_completed") => {
                let name = detail.hook_name.as_deref()?;
                let content = detail.content.as_deref().filter(|c| !c.is_empty())?;
                return Some(format!("[{name}] {content}"));
            }
            Some("goal") if !local => {
                let (_, _, parts) = crate::goal::format::notice_parts(detail, &notice.message);
                let reason = crate::goal::format::notice_reason(detail, &notice.message);
                return Some(
                    parts
                        .into_iter()
                        .chain(reason)
                        .collect::<Vec<_>>()
                        .join(" · "),
                );
            }
            _ => {}
        }
    }
    local.then(|| notice.message.clone())
}

fn seg(text: String, strip_markdown: bool, in_body: bool) -> RawSegment {
    RawSegment {
        text,
        strip_markdown,
        in_body,
    }
}

fn checkpoint_text(checkpoint: &CheckpointEntry) -> Option<String> {
    let cwd = |key| checkpoint.details.get(key).and_then(|value| value.as_str());
    if checkpoint.kind == grouping::RELOCATION {
        if let Some(to) = cwd("cwd") {
            return Some(markdown::plain(&crate::commands::cd::moved_text(
                cwd("previousCwd"),
                to,
            )));
        }
    }
    checkpoint.message.clone()
}

fn agent_result_text(result: &crate::server::AgentResultEntry) -> Option<String> {
    let verb = match result.outcome {
        AgentResultOutcome::Failed => "failed",
        AgentResultOutcome::Cancelled => "stopped",
        AgentResultOutcome::Completed | AgentResultOutcome::Unknown => return None,
    };
    let name = result.agent_name();
    Some(match result.message.as_deref().map(str::trim) {
        Some(message) if !message.is_empty() => format!("{name} {verb}: {message}"),
        _ => format!("{name} {verb}"),
    })
}
