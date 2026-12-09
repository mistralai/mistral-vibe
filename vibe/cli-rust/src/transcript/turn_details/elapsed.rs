//! A `Worked for` group's duration: from its opener to its end, less the waits for the user and the restarts.

use crate::server::HistoryEntry;
use crate::transcript::{grouping::paints_resumed, StoredEntry};

/// Milliseconds the group between `turn[opener]` and `turn[close]` worked: from the opener to the
/// closing row's creation, less the turn's questions waiting on the user and the group's restarts.
pub(super) fn worked_ms(turn: &[StoredEntry], opener: usize, close: usize) -> Option<u64> {
    let answered_by = created(turn.last()?)?;
    let question_wait = |stored| question_wait(stored, answered_by);
    let (opened, before_end) = (&turn[opener], &turn[..close]);
    let end = created(&turn[close])?;
    let start = match question_wait(opened) {
        Some((asked, _)) => asked,
        None => changed_by(opened, end)?,
    };
    let steps = &before_end[opener + 1..];
    let restarts =
        (steps.iter().enumerate()).filter_map(|(at, stored)| restart(start, &steps[..at], stored));
    let questions = before_end.iter().filter_map(question_wait);
    let mut waits: Vec<(u64, u64)> = questions.chain(restarts).collect();
    waits.sort_unstable();
    let (mut waited, mut reach) = (0, start);
    for (from, to) in waits {
        let (from, to) = (from.max(reach), to.min(end));
        if to > from {
            (waited, reach) = (waited + to - from, to);
        }
    }
    Some(end.checked_sub(start)?.saturating_sub(waited))
}

/// An `ask_user_question` call's wait: from asking to its answer or dismissal, its last update by `answered_by`.
fn question_wait(stored: &StoredEntry, answered_by: u64) -> Option<(u64, u64)> {
    let HistoryEntry::Effect(effect) = &stored.typed else {
        return None;
    };
    if !effect.is_question() {
        return None;
    }
    Some((created(stored)?, changed_by(stored, answered_by)?))
}

/// The time the session was stopped before a `resumed` checkpoint: from the latest activity `before` it.
fn restart(start: u64, before: &[StoredEntry], stored: &StoredEntry) -> Option<(u64, u64)> {
    let HistoryEntry::Checkpoint(checkpoint) = &stored.typed else {
        return None;
    };
    if !paints_resumed(checkpoint) {
        return None;
    }
    let resumed = created(stored)?;
    let last = before.iter().filter_map(|step| changed_by(step, resumed));
    Some((last.fold(start, u64::max), resumed))
}

fn created(stored: &StoredEntry) -> Option<u64> {
    stored.raw["createdAt"].as_u64()
}

/// When `stored` last changed by `limit`: its `updatedAt`, or its `createdAt` when the update came after `limit`.
fn changed_by(stored: &StoredEntry, limit: u64) -> Option<u64> {
    let created = created(stored)?;
    let updated = stored.raw["updatedAt"].as_u64().filter(|&at| at <= limit);
    Some(updated.map_or(created, |updated| updated.max(created)))
}
