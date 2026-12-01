//! What `c` and `m` copy from an item: the text as shown, or an agent message's Markdown source.

use super::items::{Item, Kind};
use crate::server::HistoryEntry;
use crate::transcript::{split_loop_prompt, Transcript};
use crate::ui::markdown;

/// Whether `c` has anything to copy: what `c` would copy, so it builds the text; frames read it cached.
pub fn copyable(transcript: &Transcript, item: &Item) -> bool {
    match item.kind {
        Kind::Assistant => source(transcript, item).is_some(),
        _ => shown(transcript, item).is_some(),
    }
}

/// `c`: the item's text as the conversation shows it; `None` for a group or an empty entry.
pub fn shown(transcript: &Transcript, item: &Item) -> Option<String> {
    let entry = transcript.entry_by_id(&item.entry)?;
    let text = match (item.kind, entry.entry) {
        (Kind::ToolGroup | Kind::WorkedFor, _) => return None,
        // A prompt copies as typed, the server's or its local echo before the server confirms it.
        (Kind::User | Kind::Notice, HistoryEntry::Message(message)) if message.role == "user" => {
            message.text("\n")
        }
        (Kind::Assistant | Kind::Notice, HistoryEntry::Message(message)) => {
            markdown::plain(&message.text("\n"))
        }
        (Kind::Loop, HistoryEntry::Message(message)) => {
            let prompt = message.text("\n");
            let (title, body) = split_loop_prompt(&prompt);
            [title, body].join("\n").trim().to_owned()
        }
        (Kind::Reasoning, HistoryEntry::Reasoning(reasoning)) => reasoning.text.clone(),
        (Kind::Subagent, HistoryEntry::Effect(effect)) => match entry.attached_output {
            Some(output) => output.to_owned(),
            None => body(&effect.body()),
        },
        (Kind::Tool, HistoryEntry::Effect(effect)) => body(&effect.body()),
        (_, HistoryEntry::Notice(notice)) => notice.message.clone(),
        (_, HistoryEntry::Checkpoint(checkpoint)) => checkpoint_text(checkpoint)?,
        (_, HistoryEntry::Interrupt(_)) => INTERRUPTED.to_owned(),
        _ => return None,
    };
    // Blank lines around it go; every line keeps its indent, a first code line's included.
    let text = text.trim_matches(['\n', '\r']);
    (!text.trim().is_empty()).then(|| text.to_owned())
}

/// What an interrupt marker reads, without its `/retry` offer.
const INTERRUPTED: &str = "Interrupted · What should Vibe do instead?";

/// A checkpoint's status line: a move names both folders, the rest show their message.
fn checkpoint_text(checkpoint: &crate::server::CheckpointEntry) -> Option<String> {
    let cwd = |key| checkpoint.details.get(key).and_then(|value| value.as_str());
    if checkpoint.kind == crate::transcript::grouping::RELOCATION {
        if let Some(to) = cwd("cwd") {
            return Some(markdown::plain(&crate::commands::cd::moved_text(
                cwd("previousCwd"),
                to,
            )));
        }
    }
    checkpoint.message.clone()
}

/// `m`: an agent message's Markdown source, as `/copy` and `/raw` give it.
pub fn source(transcript: &Transcript, item: &Item) -> Option<String> {
    if item.kind != Kind::Assistant {
        return None;
    }
    match transcript.entry_by_id(&item.entry)?.entry {
        HistoryEntry::Message(message) => {
            Some(message.text("\n")).filter(|text| !text.trim().is_empty())
        }
        _ => None,
    }
}

/// A tool call's result lines, as unfolded.
fn body(lines: &[crate::server::BodyLine]) -> String {
    let rows: Vec<String> = lines
        .iter()
        .map(|line| format!("{}{}", line.lead, line.text))
        .collect();
    rows.join("\n")
}
