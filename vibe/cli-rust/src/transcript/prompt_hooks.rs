//! Pre-agent hook lines hang under the prompt they ran on, before or after it in history.

use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};

use super::{grouping, StoredEntry, Transcript};
use crate::server::{is_steer, HistoryEntry, NoticeDetail};

/// Where a visible pre-agent hook line paints.
#[derive(PartialEq)]
enum Placement {
    /// Under the prompt at this index.
    Under(usize),
    /// Nowhere: a line naming no turn, which a later run replaced before any prompt.
    Replaced,
    /// On its own row: its turn shows no prompt, or its hooks still run.
    Alone,
}

/// The detail of a notice of the pre-agent hooks, if `entry` is one.
pub(super) fn pre_agent_notice(entry: &HistoryEntry) -> Option<&NoticeDetail> {
    let HistoryEntry::Notice(notice) = entry else {
        return None;
    };
    let detail = notice.detail.as_ref()?;
    let hook = detail.kind.as_deref()?.starts_with("hook_");
    (hook && detail.scope.as_deref() == Some("pre_agent")).then_some(detail)
}

/// The detail of a pre-agent hook notice of `kind`, if `entry` is one.
fn pre_agent<'a>(entry: &'a HistoryEntry, kind: &str) -> Option<&'a NoticeDetail> {
    pre_agent_notice(entry).filter(|detail| detail.kind.as_deref() == Some(kind))
}

fn is_settled_prompt(stored: &StoredEntry) -> bool {
    !stored.pending
        && !is_steer(&stored.raw)
        && matches!(&stored.typed, HistoryEntry::Message(message) if message.role == "user")
}

/// The turn the server recorded `stored` in. Hook notices name it since hooks
/// carry their turn; older sessions, and local echoes, name none.
fn turn_of(stored: &StoredEntry) -> Option<&str> {
    stored.raw["turnId"].as_str()
}

impl Transcript {
    /// Whether the pre-agent hook line at `index` paints inside a prompt or not at all.
    pub(super) fn hangs_under_prompt(&self, index: usize) -> bool {
        self.placement(index)
            .is_some_and(|placement| placement != Placement::Alone)
    }

    /// The pre-agent hook lines hanging under `index` in order, with their revs folded into its rev.
    pub(super) fn prompt_hook_lines(&self, index: usize) -> (Vec<&NoticeDetail>, u64) {
        let base = self.entries[index].rev;
        if !is_settled_prompt(&self.entries[index]) {
            return (Vec::new(), base);
        }
        let start = (0..index)
            .rev()
            .find(|&at| !self.paints_nothing(at))
            .map_or(0, |at| at + 1);
        let end = (index + 1..self.entries.len())
            .find(|&at| !self.paints_nothing(at))
            .unwrap_or(self.entries.len());
        let mut lines = Vec::new();
        let mut hasher = None;
        for at in (start..index).chain(index + 1..end) {
            let stored = &self.entries[at];
            let Some(detail) = pre_agent(&stored.typed, "hook_completed") else {
                continue;
            };
            if self.placement(at) != Some(Placement::Under(index)) {
                continue;
            }
            let h = hasher.get_or_insert_with(|| {
                let mut h = DefaultHasher::new();
                base.hash(&mut h);
                h
            });
            stored.id.hash(h);
            stored.rev.hash(h);
            lines.push(detail);
        }
        (lines, hasher.map_or(base, |h| h.finish()))
    }

    /// Where the visible pre-agent hook line at `index` paints relative to its turn's prompt.
    fn placement(&self, index: usize) -> Option<Placement> {
        let stored = &self.entries[index];
        pre_agent(&stored.typed, "hook_completed")?;
        if grouping::is_hidden_hook_notice(&stored.typed, &self.entries[..index]) {
            return None;
        }
        let turn = turn_of(stored);
        if let Some(turn) = turn {
            if let Some(at) = (0..index).rev().find(|&at| !self.paints_nothing(at)) {
                let prev = &self.entries[at];
                if is_settled_prompt(prev) && turn_of(prev) == Some(turn) {
                    return Some(Placement::Under(at));
                }
            }
        }
        for at in index + 1..self.entries.len() {
            let next = &self.entries[at];
            if is_settled_prompt(next) {
                // A local echo names no turn until the server records it.
                if turn.is_none() || turn_of(next).is_none_or(|id| Some(id) == turn) {
                    return Some(Placement::Under(at));
                }
                return Some(Placement::Alone);
            }
            // Older sessions name no turn: a rewind there kept the cut turn's run.
            if turn.is_none() && pre_agent(&next.typed, "hook_run_started").is_some() {
                return Some(Placement::Replaced);
            }
            if !self.paints_nothing(at) {
                return Some(Placement::Alone);
            }
        }
        Some(Placement::Alone)
    }

    /// Rows a pre-agent hook line looks past for its prompt: hook notices and rows that paint nothing.
    fn paints_nothing(&self, index: usize) -> bool {
        let stored = &self.entries[index];
        pre_agent(&stored.typed, "hook_completed").is_some()
            || self.is_hidden(index)
            || grouping::renders_nothing(&stored.typed, stored.local)
    }
}
