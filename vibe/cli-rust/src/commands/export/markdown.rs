//! A conversation rendered as a Markdown document.

use pulldown_cmark::{CodeBlockKind, Event, Parser, Tag};

use crate::server::{CheckpointEntry, EffectEntry, HistoryEntry, NoticeEntry};
use crate::transcript::grouping::{is_manual_shell, SUMMARY};
use crate::transcript::Transcript;
use crate::utils::clean::clean_output;

/// `title` as a `#` heading, then a `## User` or `## Assistant` section each time the speaker changes.
pub fn markdown(title: Option<&str>, transcript: &Transcript) -> String {
    let title = title.map(|title| title.split_whitespace().collect::<Vec<_>>().join(" "));
    let title = title.filter(|title| !title.is_empty());
    let mut out = format!("# {}\n", title.as_deref().unwrap_or("Vibe session"));
    let mut speaker = "";
    for line in transcript.lines() {
        let discarded = transcript
            .entry_raw(line.id)
            .is_some_and(|entry| entry["outcome"]["type"] == "discarded");
        if line.local || line.pending || discarded || line.entry.in_progress() {
            continue;
        }
        let (role, body) = match line.entry {
            HistoryEntry::Message(message)
                if matches!(message.role.as_str(), "user" | "assistant") =>
            {
                let text = message.text("\n");
                if text.trim().is_empty() {
                    continue;
                }
                (message.role.as_str(), message_body(text.trim_end()))
            }
            HistoryEntry::Effect(effect) if effect.is_terminal() => {
                let role = if is_manual_shell(line.entry) {
                    "user"
                } else {
                    "assistant"
                };
                (role, tool(effect, line.attached_output))
            }
            HistoryEntry::AgentResult(result) => match result.headline() {
                Some(headline) => ("assistant", quoted(&headline)),
                None => continue,
            },
            HistoryEntry::Checkpoint(checkpoint) if checkpoint.kind == SUMMARY => {
                ("", summary(checkpoint))
            }
            HistoryEntry::Notice(notice) => match goal(notice) {
                Some(goal) => ("", goal),
                None => continue,
            },
            _ => continue,
        };
        // A summary or a goal belongs to no speaker: the next message names its own again.
        if role != speaker && !role.is_empty() {
            out.push_str(if role == "user" {
                "\n## User\n"
            } else {
                "\n## Assistant\n"
            });
        }
        speaker = role;
        out.push_str(&body);
    }
    inert(out)
}

/// Close a code fence only if it would swallow the next heading.
fn message_body(text: &str) -> String {
    let mut body = format!("\n{text}\n");
    if !text.contains("```") && !text.contains("~~~") {
        return body;
    }
    let probe = format!("{body}\n## Next\n");
    for (event, range) in Parser::new(&probe).into_offset_iter() {
        if let Event::Start(Tag::CodeBlock(CodeBlockKind::Fenced(_))) = event {
            if range.end > body.len() {
                let opening = probe[range].trim_start();
                let marker = opening.as_bytes()[0];
                let len = opening.bytes().take_while(|&b| b == marker).count();
                body.push_str(&opening[..len]);
                body.push('\n');
                break;
            }
        }
    }
    body
}

/// `### Tool: <name>`, then its arguments and its result (a subagent's attached answer), each fenced.
fn tool(effect: &EffectEntry, attached_output: Option<&str>) -> String {
    let (verb, _, _) = effect.summary();
    let name = effect
        .tool_name()
        .unwrap_or(if verb.is_empty() { "tool" } else { verb });
    let mut out = format!("\n### Tool: {name}\n");
    if let Some(input) = effect.input().filter(|input| !input.is_null()) {
        out.push_str(&fenced(
            "json",
            &serde_json::to_string_pretty(input).unwrap_or_default(),
        ));
    }
    // The transcript cuts a long error; the export keeps all of it.
    let body = if effect.status() == Some("failed") {
        format!("Error: {}", clean_output(effect.error_message()))
    } else if let Some(edit) = effect.file_edit_output() {
        let mut rows = Vec::new();
        for change in crate::ui::transcript::occurrences(&edit) {
            if let Some(line) = change.start_line {
                rows.push(format!("@@ line {line} @@"));
            }
            rows.extend(change.old_lines.lines().map(|line| format!("-{line}")));
            rows.extend(change.new_lines.lines().map(|line| format!("+{line}")));
        }
        clean_output(&rows.join("\n"))
    } else {
        let body = effect.body();
        let body = body.iter().map(|line| match &line.link {
            Some(url) if url != &line.text => {
                format!("{}{} ({})", line.lead, line.text, clean_output(url))
            }
            _ => format!("{}{}", line.lead, line.text),
        });
        body.collect::<Vec<_>>().join("\n")
    };
    // A subagent's attached answer stands for its result, as in session navigation.
    let answer = attached_output.map(clean_output);
    let result = answer
        .filter(|answer| !answer.trim().is_empty())
        .unwrap_or(body);
    if !result.trim().is_empty() {
        out.push_str(&fenced("", &result));
    }
    out
}

/// `Conversation summarized`, then the summary that replaced the earlier messages, quoted.
fn summary(checkpoint: &CheckpointEntry) -> String {
    let message = checkpoint
        .message
        .as_deref()
        .unwrap_or("Conversation summarized");
    let summary = checkpoint
        .details
        .get("summary")
        .and_then(|value| value.as_str());
    let text = match summary.map(str::trim).filter(|summary| !summary.is_empty()) {
        Some(summary) => format!("{message}\n\n{summary}"),
        None => message.to_owned(),
    };
    quoted(&text)
}

/// A goal notice as the transcript paints it: `Goal set · <objective>`.
fn goal(notice: &NoticeEntry) -> Option<String> {
    let detail = notice.detail.as_deref()?;
    (detail.kind.as_deref() == Some("goal"))
        .then(|| quoted(&crate::goal::format::notice_line(detail, &notice.message)))
}

/// `text` quoted line by line.
fn quoted(text: &str) -> String {
    let quoted = clean_output(text)
        .lines()
        .map(|line| format!("> {line}").trim_end().to_owned() + "\n")
        .collect::<String>();
    format!("\n{quoted}")
}

/// `body` in a fence longer than any backtick run inside it.
fn fenced(lang: &str, body: &str) -> String {
    let longest = body.split(|ch| ch != '`').map(str::len).max().unwrap_or(0);
    let fence = "`".repeat(longest.max(2) + 1);
    format!("\n{fence}{lang}\n{}\n{fence}\n", body.trim_end())
}

/// Parse the complete document: references can span messages and escaping HTML can expose images.
fn inert(mut text: String) -> String {
    for _ in 0..3 {
        if !text.contains('<') && !text.contains("![") {
            return text;
        }
        let mut out = String::new();
        let mut start = 0;
        for (event, range) in Parser::new(&text).into_offset_iter() {
            match event {
                Event::Start(Tag::Image { .. }) => {
                    out.push_str(&text[start..range.start]);
                    start = range.start + 1;
                }
                Event::Html(_) | Event::InlineHtml(_) if text[range.clone()].contains('<') => {
                    out.push_str(&text[start..range.start]);
                    out.push_str(&text[range.clone()].replace('<', "&lt;"));
                    start = range.end;
                }
                _ => {}
            }
        }
        if start == 0 {
            return text;
        }
        out.push_str(&text[start..]);
        text = out;
    }
    // Bound reparsing even for long runs of image markers.
    text.replace('<', "&lt;").replace("![", "&#33;[")
}
