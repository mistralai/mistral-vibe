//! The conversation's navigable items, listed from the laid-out entries a frame paints.

use std::collections::HashSet;

use crate::server::HistoryEntry;
use crate::transcript::{Transcript, TranscriptEntry};
use crate::utils::transcript_cache::TranscriptLayout;

/// What an item is, which decides the actions it offers.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    User,
    Assistant,
    Loop,
    Reasoning,
    Tool,
    Subagent,
    ToolGroup,
    WorkedFor,
    Notice,
}

impl Kind {
    /// A group whose members Right walks into.
    pub fn is_group(self) -> bool {
        matches!(self, Kind::ToolGroup | Kind::WorkedFor)
    }
}

/// One item: the entry id or group key it is painted and folded by, which stays stable while indices shift.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Item {
    pub key: String,
    pub kind: Kind,
    /// The id of the entry it starts at, to read its text however indices moved since.
    pub entry: String,
    /// The entries a folded group hides behind its header, where a cursor on one of them lands.
    pub hides: Vec<String>,
    /// Layout rows `[top, bottom)` it spans, for scrolling it into view.
    pub top: u16,
    pub bottom: u16,
    /// The open group it sits in; Left leaves to it.
    pub parent: Option<String>,
    /// Whether Space, Enter, ← and → fold or unfold it.
    pub folds: bool,
    /// Whether it shows unfolded: ← folds it, → enters it when it is a group.
    pub open: bool,
}

/// Rows a group's opening adds above its first member: the gap row and the header row.
const OPENING: u16 = 2;

/// The blank row closing a prompt, under its band.
const SEPARATOR: u16 = 1;

/// Whether a prompt, its local echo included, paints the blank row closing it: not before another prompt, and a plain one not when steered.
fn closes_with_separator(entry: &TranscriptEntry<'_>) -> bool {
    let HistoryEntry::Message(message) = entry.entry else {
        return false;
    };
    if message.role != "user" || entry.followed_by_user {
        return false;
    }
    entry.fired_loop.is_some() || !entry.steer
}

/// The kind of a lone entry, `None` for one with nothing to act on.
fn kind_of(entry: &TranscriptEntry<'_>) -> Option<Kind> {
    if entry.pending {
        return None;
    }
    Some(match entry.entry {
        HistoryEntry::Message(message) => match message.role.as_str() {
            "user" if entry.fired_loop.is_some() => Kind::Loop,
            "user" if !entry.local => Kind::User,
            "assistant" => Kind::Assistant,
            _ => Kind::Notice,
        },
        HistoryEntry::Reasoning(_) => Kind::Reasoning,
        HistoryEntry::Effect(effect) if effect.is_subagent() => Kind::Subagent,
        HistoryEntry::Effect(_) => Kind::Tool,
        HistoryEntry::Notice(_) | HistoryEntry::Checkpoint(_) | HistoryEntry::Interrupt(_) => {
            Kind::Notice
        }
        _ => return None,
    })
}

/// A group header while it is being listed: its item's position and the group key whose last member ends it.
struct Open {
    at: usize,
    key: String,
}

/// The painted items, oldest first: a folded group is one item, an open one its header then its members.
pub fn list(
    transcript: &Transcript,
    layout: &TranscriptLayout,
    expanded: &HashSet<String>,
) -> Vec<Item> {
    let mut items: Vec<Item> = Vec::new();
    // Folded headers still taking their members' rows, ended by the first entry past the group.
    let mut folded: Vec<Open> = Vec::new();
    // Open headers whose band still reaches down to their members, ended the same way.
    let mut unfolded: Vec<Open> = Vec::new();
    for laid in &layout.entries {
        let Some(entry) = transcript.entry(laid.index) else {
            continue;
        };
        let turn = layout.details_of(laid.index);
        let tool_group = entry.group.as_ref().map(|group| group.key.as_str());
        let bottom = laid.top.saturating_add(laid.height);
        let inside =
            |key: &str| Some(key) == tool_group || turn.is_some_and(|turn| turn.key == key);
        folded.retain(|open| {
            let inside = inside(&open.key);
            if inside {
                let header = &mut items[open.at];
                header.bottom = header.bottom.max(bottom);
                header.hides.push(entry.id.to_owned());
                // A group nested in it folds away with it: a cursor on its header lands here too.
                let nested = tool_group.filter(|group| *group != open.key);
                header.hides.extend(nested.map(str::to_owned));
            }
            inside
        });
        // An open header's band runs down its members too.
        unfolded.retain(|open| {
            let inside = inside(&open.key);
            if inside {
                let header = &mut items[open.at];
                header.bottom = header.bottom.max(bottom);
            }
            inside
        });
        let mut top = laid.top;
        let mut header = |key: &str, kind, parent: Option<String>, top: &mut u16| {
            let open = expanded.contains(key);
            let row = top.saturating_add(1);
            let header = Open {
                at: items.len(),
                key: key.to_owned(),
            };
            match open {
                true => unfolded.push(header),
                false => folded.push(header),
            }
            items.push(Item {
                key: key.to_owned(),
                kind,
                entry: entry.id.to_owned(),
                // Folded, it hides its first entry and a tool group opening on it.
                hides: match open {
                    true => Vec::new(),
                    false => std::iter::once(entry.id)
                        .chain(tool_group.filter(|group| *group != key))
                        .map(str::to_owned)
                        .collect(),
                },
                top: row,
                bottom: bottom.max(row.saturating_add(1)),
                parent,
                folds: true,
                open,
            });
            *top = top.saturating_add(OPENING);
            open
        };
        if let Some(turn) = turn.filter(|turn| turn.first == laid.index) {
            header(&turn.key, Kind::WorkedFor, None, &mut top);
        }
        if turn.is_some_and(|turn| !expanded.contains(&turn.key)) {
            continue;
        }
        let mut parent = turn.map(|turn| turn.key.clone());
        if let Some(group) = entry.group.as_ref() {
            if group.first && !header(&group.key, Kind::ToolGroup, parent.clone(), &mut top) {
                continue;
            }
            if !expanded.contains(&group.key) {
                continue;
            }
            parent = Some(group.key.clone());
        }
        let Some(kind) = kind_of(&entry).filter(|_| bottom > top) else {
            continue;
        };
        // A prompt's band stops above the separator closing it, where it paints one.
        let bottom = match closes_with_separator(&entry) {
            true => bottom.saturating_sub(SEPARATOR).max(top.saturating_add(1)),
            false => bottom,
        };
        items.push(Item {
            key: entry.id.to_owned(),
            kind,
            entry: entry.id.to_owned(),
            hides: Vec::new(),
            top,
            bottom,
            parent,
            folds: transcript.folds(entry.id),
            open: entry.is_open(expanded) || entry.pastes_open(expanded) != 0,
        });
    }
    items
}
