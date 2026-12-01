//! Goal notices paint a row, anchored on the turn they belong to.

use serde_json::Value;

use super::StoredEntry;
use crate::server::HistoryEntry;

pub fn is_goal(entry: &HistoryEntry) -> bool {
    matches!(
        entry,
        HistoryEntry::Notice(notice)
            if notice.detail.as_ref().and_then(|detail| detail.kind.as_deref()) == Some("goal")
    )
}

/// A server goal notice: it stands apart from the `Worked for` steps around it.
pub(super) fn is_server_goal(stored: &StoredEntry) -> bool {
    !stored.local && is_goal(&stored.typed)
}

/// A goal call that set or ended the goal, once a later goal notice says it: it paints nothing.
/// A failed one stays, and so does one whose notice waits for the turn's end.
pub(super) fn is_told_by_notice(entries: &[StoredEntry], index: usize) -> bool {
    let HistoryEntry::Effect(effect) = &entries[index].typed else {
        return false;
    };
    let tool = effect
        .detail
        .as_ref()
        .and_then(|detail| detail.tool_name.as_deref());
    matches!(tool, Some("vibe.create_goal" | "vibe.update_goal"))
        && effect.status() == Some("completed")
        && effect.success()
        && entries[index + 1..].iter().any(is_server_goal)
}

/// The events recorded once the turn that stopped the goal ended. A `paused`
/// notice carries a turn only when the model paused the goal in it.
const STOP_EVENTS: [&str; 6] = [
    "completed",
    "blocked",
    "budget_limited",
    "usage_limited",
    "interrupted",
    "paused",
];

/// Where a goal notice tied to a turn goes, when not at the end: a `continued`
/// notice heads the output its turn streamed before it was recorded, and a stop
/// notice follows its turn when a later turn already started.
pub(super) fn anchor(prior: &[StoredEntry], entry: &HistoryEntry, raw: &Value) -> Option<usize> {
    let HistoryEntry::Notice(notice) = entry else {
        return None;
    };
    let detail = notice.detail.as_ref()?;
    if detail.kind.as_deref() != Some("goal") {
        return None;
    }
    let turn = raw.get("turnId").and_then(Value::as_str)?;
    let in_turn = |stored: &StoredEntry| !stored.local && turn_of(stored) == Some(turn);
    match detail.event.as_deref()? {
        "continued" => prior
            .iter()
            .position(|stored| in_turn(stored) && !opens_turn(&stored.typed)),
        event if STOP_EVENTS.contains(&event) => {
            let last = prior.iter().rposition(in_turn)?;
            let later = prior[last + 1..]
                .iter()
                .any(|stored| !stored.local && turn_of(stored).is_some_and(|id| id != turn));
            later.then_some(last + 1)
        }
        _ => None,
    }
}

/// The turn's user message, or a notice of the pre_agent hooks that ran before it.
fn opens_turn(entry: &HistoryEntry) -> bool {
    match entry {
        HistoryEntry::Message(message) => message.role == "user",
        HistoryEntry::Notice(notice) => notice
            .detail
            .as_ref()
            .is_some_and(|detail| detail.scope.as_deref() == Some("pre_agent")),
        _ => false,
    }
}

fn turn_of(stored: &StoredEntry) -> Option<&str> {
    stored.raw.get("turnId").and_then(Value::as_str)
}
