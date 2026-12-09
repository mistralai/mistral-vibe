//! A sent prompt's collapsed pastes, each folding open or shut on its own key.

use std::collections::HashSet;

use super::{Transcript, TranscriptEntry};
use crate::collapsed_pastes::{marker_count, MAX_OPENABLE};
use crate::server::{HistoryEntry, MessageEntry};

const KEY_PREFIX: &str = "paste:";

/// The fold key of the `index`th paste of the prompt `id`.
pub fn paste_key(id: &str, index: usize) -> String {
    format!("{KEY_PREFIX}{index}:{id}")
}

/// Whether `key` names one paste of a prompt.
pub fn is_paste_key(key: &str) -> bool {
    key.starts_with(KEY_PREFIX)
}

/// The prompt id and paste index `key` names.
fn parse(key: &str) -> Option<(&str, usize)> {
    let (index, id) = key.strip_prefix(KEY_PREFIX)?.split_once(':')?;
    Some((id, index.parse().ok()?))
}

/// The user prompt `entry` holds, unless a loop sent it.
fn prompt(entry: &HistoryEntry, looped: bool) -> Option<&MessageEntry> {
    let HistoryEntry::Message(message) = entry else {
        return None;
    };
    (message.role == "user" && !looped).then_some(message)
}

impl Transcript {
    /// How many collapsed pastes the prompt `id` holds that can unfold, counted from its markers alone.
    fn paste_count(&self, id: &str) -> usize {
        let stored = self
            .indices
            .get(id)
            .and_then(|&index| self.entries.get(index));
        let Some(stored) = stored else {
            return 0;
        };
        prompt(&stored.typed, stored.fired_loop.is_some()).map_or(0, |message| {
            marker_count(message.user_display_content.as_ref()).min(MAX_OPENABLE)
        })
    }

    /// Whether `id` is a prompt holding a collapsed paste.
    pub fn holds_paste(&self, id: &str) -> bool {
        self.paste_count(id) > 0
    }

    /// Fold the one paste `key` names open or shut; `None` when it names none, else whether it opened.
    pub(super) fn toggle_paste(&self, expanded: &mut HashSet<String>, key: &str) -> Option<bool> {
        let (prompt, index) = parse(key)?;
        if index >= self.paste_count(prompt) {
            return None;
        }
        let opened = !expanded.remove(key);
        if opened {
            expanded.insert(key.to_owned());
        }
        Some(opened)
    }

    /// Fold every paste of the prompt `id` shut when any shows in full, else open; `None` when it holds none.
    pub fn toggle_pastes(&self, expanded: &mut HashSet<String>, id: &str) -> Option<bool> {
        let keys: Vec<String> = (0..self.paste_count(id))
            .map(|i| paste_key(id, i))
            .collect();
        if keys.is_empty() {
            return None;
        }
        let shown = keys.iter().any(|key| expanded.contains(key));
        for key in keys {
            match shown {
                true => expanded.remove(&key),
                false => expanded.insert(key),
            };
        }
        Some(!shown)
    }
}

impl TranscriptEntry<'_> {
    /// The pastes this prompt shows in full, bit `i` for its `i`th.
    pub fn pastes_open(&self, expanded: &HashSet<String>) -> u64 {
        let Some(message) = prompt(self.entry, self.fired_loop.is_some()) else {
            return 0;
        };
        let count = marker_count(message.user_display_content.as_ref()).min(MAX_OPENABLE);
        (0..count)
            .filter(|&index| expanded.contains(&paste_key(self.id, index)))
            .fold(0, |open, index| open | 1 << index)
    }
}
