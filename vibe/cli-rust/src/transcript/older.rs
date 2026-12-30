//! Older server history pages prepended above the loaded transcript.

use serde_json::Value;

use super::{entry_id, Transcript};
use crate::server::PublicSessionState;

/// Where `session/history/list` resumes paging backward (the server's `history_before_cursor`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HistoryCursor {
    pub session_id: String,
    pub before: String,
}

impl HistoryCursor {
    pub fn of(state: &PublicSessionState) -> Option<Self> {
        Some(Self {
            session_id: state.session.id.clone(),
            before: state.history_before_cursor.clone()?,
        })
    }
}

impl Transcript {
    /// A settled transcript of a whole history read from the server.
    pub fn from_history(history: Vec<Value>) -> Self {
        let mut transcript = Self::default();
        for raw in history {
            transcript.insert(raw, true);
        }
        transcript
    }

    pub fn history_before_cursor(&self) -> Option<&HistoryCursor> {
        self.history_before_cursor.as_ref()
    }

    /// Prepend the page answering `cursor`; `None` once this transcript pages elsewhere.
    pub fn prepend_history(
        &mut self,
        cursor: &HistoryCursor,
        items: Vec<Value>,
        next: Option<String>,
    ) -> Option<usize> {
        if self.history_before_cursor.as_ref() != Some(cursor) {
            return None;
        }
        let mut page = Transcript {
            show_reasoning: self.show_reasoning,
            hides_live_waits: self.hides_live_waits,
            next_rev: self.next_rev,
            ..Transcript::default()
        };
        for raw in items {
            if entry_id(&raw).is_some_and(|id| !self.indices.contains_key(&id)) {
                page.insert(raw, true);
            }
        }
        // A running compaction blocks its turn, so it is always among the newest rows.
        page.settle_compactions(None);
        let added = page.entries.len();
        // A page that holds only entries already shown still moves the cursor back; one that
        // names the cursor it answers cannot, so paging ends there.
        self.history_before_cursor = next
            .filter(|before| *before != cursor.before)
            .map(|before| HistoryCursor {
                session_id: cursor.session_id.clone(),
                before,
            });
        if added == 0 {
            return Some(0);
        }
        self.next_rev = page.next_rev;
        self.hidden.extend(page.hidden);
        page.entries.append(&mut self.entries);
        self.entries = page.entries;
        for (position, stored) in self.entries.iter().enumerate() {
            self.indices.insert(stored.id.clone(), position);
        }
        // The seam can regroup the first shifted rows, so they measure again.
        for position in added..self.entries.len() {
            self.next_rev += 1;
            self.entries[position].rev = self.next_rev;
            if self.splits_tool_group(position) {
                break;
            }
        }
        Some(added)
    }
}
