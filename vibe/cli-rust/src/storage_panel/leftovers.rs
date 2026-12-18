//! Leftover cleanup: the worktrees and folders offered, their sizes, the clean request and its result rows.

use std::collections::HashSet;
use std::sync::Arc;

use super::actions::{plural, status};
use super::clean_progress::Tracker;
use super::model::{space, Estimate, Space};
use super::outcome::{apply_answer, kept_row};
use super::{report, request, warn, View};
use crate::app::App;
use crate::server::{
    Client, StorageLeftoverKept, StorageLeftoversCleanParams, StorageLeftoversCleanResponse,
    StorageSnapshot,
};

/// One offered leftover: an unclaimed worktree or a folder with no claim and no `.git`.
#[derive(Clone, Debug)]
pub struct Item {
    pub id: String,
    pub worktree: bool,
    /// The repository name; empty for a folder.
    pub name: String,
    pub branch: Option<String>,
    pub path: String,
    /// `None`: a worktree not measured yet.
    pub bytes: Option<u64>,
    /// Created outside Vibe (no claim record).
    pub unmanaged: bool,
    /// A managed worktree whose Git checkout is broken: removed without a snapshot, offered unchecked.
    pub broken: bool,
}

/// A clean request in flight: what it started from, for the result row and telemetry.
pub(super) struct Pending {
    offered: usize,
    selected: usize,
    estimate: Estimate,
    items: Vec<Item>,
    measured_at: u64,
    pub(super) progress: Tracker,
}

/// Every offered leftover, worktrees first, sized from the same snapshot.
pub fn items(snapshot: &StorageSnapshot) -> Vec<Item> {
    let cleanup = &snapshot.leftover_cleanup;
    let map_worktree = |id: &String, broken: bool| {
        let worktree = snapshot.worktrees.iter().find(|w| w.id == *id);
        Item {
            id: id.clone(),
            worktree: true,
            name: worktree
                .and_then(|w| w.repo_name.clone())
                .unwrap_or_default(),
            branch: worktree.and_then(|w| w.branch.clone()),
            path: worktree.map_or_else(|| id.clone(), |w| w.path.clone()),
            bytes: worktree.and_then(|w| w.bytes),
            unmanaged: worktree.is_some_and(|w| !w.managed),
            broken,
        }
    };
    let worktrees = cleanup
        .worktree_ids
        .iter()
        .map(|id| map_worktree(id, false));
    let broken = cleanup
        .broken_worktree_ids
        .iter()
        .map(|id| map_worktree(id, true));
    let folders = cleanup.unknown_folders.iter().map(|folder| Item {
        id: folder.id.clone(),
        worktree: false,
        name: String::new(),
        branch: None,
        path: folder.path.clone(),
        bytes: Some(folder.bytes),
        unmanaged: false,
        broken: false,
    });
    worktrees.chain(broken).chain(folders).collect()
}

/// Any leftover to offer, even only broken worktrees: the review is where they show.
pub fn offered(snapshot: &StorageSnapshot) -> bool {
    !items(snapshot).is_empty()
}

/// Only broken worktrees (unchecked by default) are left: no count or size on the entry.
pub fn only_broken(snapshot: &StorageSnapshot) -> bool {
    let items = items(snapshot);
    !items.is_empty() && items.iter().all(|item| item.broken)
}

/// The selected items' sizes; `at_least` when a selected worktree is not measured yet.
pub fn estimate(snapshot: &StorageSnapshot, selected: &HashSet<String>) -> Estimate {
    sum(items(snapshot).iter().filter(|i| selected.contains(&i.id)))
}

fn sum<'a>(items: impl Iterator<Item = &'a Item>) -> Estimate {
    items.fold(Estimate::default(), |estimate, item| Estimate {
        bytes: estimate.bytes + item.bytes.unwrap_or(0),
        at_least: estimate.at_least || item.bytes.is_none(),
    })
}

/// `Clean up 2 leftover worktrees and 1 folder`, counting checked items only.
pub fn suggestion_text(snapshot: &StorageSnapshot) -> String {
    let cleanup = &snapshot.leftover_cleanup;
    if only_broken(snapshot) {
        let broken = cleanup.broken_worktree_ids.len();
        return plural(
            broken,
            "broken worktree to review",
            "broken worktrees to review",
        );
    }
    let worktrees = cleanup.worktree_ids.len();
    let folders = cleanup.unknown_folders.len();
    let what = match (worktrees, folders) {
        (w, 0) => plural(w, "leftover worktree", "leftover worktrees"),
        (0, f) => plural(f, "leftover folder", "leftover folders"),
        (w, f) => format!(
            "{} and {}",
            plural(w, "leftover worktree", "leftover worktrees"),
            plural(f, "folder", "folders")
        ),
    };
    format!("Clean up {what}")
}

/// Enter in the cleanup review: one `storage/leftovers/clean` with the selected ids.
pub(super) fn start(app: &mut App, client: &Arc<Client>) {
    if let Some(params) = begin(app) {
        request::clean(app, client, params);
    }
}

/// Mark the cleanup in flight and build its request; `None` when nothing is selected.
pub fn begin(app: &mut App) -> Option<StorageLeftoversCleanParams> {
    let snapshot = app.storage.usage.snapshot.as_ref()?;
    let measured_at = snapshot.measured_at;
    let review = &app.storage.review;
    let items: Vec<Item> = items(snapshot)
        .into_iter()
        .filter(|item| review.order.contains(&item.id))
        .collect();
    let chosen: Vec<&Item> = items
        .iter()
        .filter(|item| review.selected.contains(&item.id))
        .collect();
    if chosen.is_empty() {
        warn(app, "Select at least one item to clean up.");
        return None;
    }
    let ids = |keep: fn(&Item) -> bool| {
        chosen
            .iter()
            .filter(|i| keep(i))
            .map(|i| i.id.clone())
            .collect()
    };
    let operation_id = uuid::Uuid::new_v4().to_string();
    let params = StorageLeftoversCleanParams {
        operation_id: operation_id.clone(),
        worktree_ids: ids(|item| item.worktree && !item.broken),
        broken_worktree_ids: ids(|item| item.worktree && item.broken),
        folder_ids: ids(|item| !item.worktree),
    };
    let count = plural(chosen.len(), "item", "items");
    let busy = format!("Cleaning up {count}…");
    app.storage.cleanup = Some(Pending {
        offered: review.order.len(),
        selected: chosen.len(),
        estimate: sum(chosen.into_iter()),
        items,
        measured_at,
        progress: Tracker::new(operation_id, busy.clone()),
    });
    app.storage.busy = Some(busy);
    Some(params)
}

/// The server answered: write the result rows, drop the removed items, and wait for the refresh it started.
pub fn cleaned(app: &mut App, answer: Result<StorageLeftoversCleanResponse, String>) {
    app.storage.busy = None;
    let Some(pending) = app.storage.cleanup.take() else {
        return;
    };
    app.storage.view = View::Panel;
    let answer = answer.unwrap_or_else(|error| {
        crate::notices::failed(app, &format!("Failed to clean up leftovers: {error}"));
        StorageLeftoversCleanResponse::default()
    });
    report::leftover_cleanup(
        app,
        &report::CleanupCounts {
            offered: pending.offered,
            selected: pending.selected,
            removed: answer.removed.len(),
            kept: answer.kept.len(),
            estimated: pending.estimate.bytes,
            cancelled: answer.cancelled,
        },
    );
    let removed: HashSet<&String> = answer.removed.iter().collect();
    let freed = sum(pending.items.iter().filter(|i| removed.contains(&i.id)));
    let summary = (!removed.is_empty()).then(|| {
        let items = plural(removed.len(), "item", "items");
        format!("Cleaned up {items}. {}", space(Space::Freed, Some(freed)))
    });
    match (answer.cancelled, summary) {
        (true, Some(text)) => status(app, &format!("Cleanup cancelled. {text}")),
        (true, None) => status(app, "Cleanup cancelled."),
        (false, Some(text)) => status(app, &text),
        (false, None) => {}
    }
    let snapshot = app.storage.usage.snapshot.as_ref();
    let text = kept_text(&answer.kept, snapshot, ("item", "items"));
    if let Some(text) = text {
        status(app, &text);
    }
    drop_removed(app, &removed, pending.measured_at);
}

/// `Kept 2 items: in use (dashboard/scopes), already gone (target).`: a worktree the snapshot
/// names by its repository, anything else by its folder.
pub fn kept_text(
    kept: &[StorageLeftoverKept],
    snapshot: Option<&StorageSnapshot>,
    noun: (&str, &str),
) -> Option<String> {
    let named: Vec<(String, &str)> = kept
        .iter()
        .map(|kept| (kept_name(&kept.id, snapshot), reason(&kept.reason)))
        .collect();
    kept_row(&named, noun)
}

/// `<repo>/<folder>` for a worktree with a repository name, else the id's last segment.
pub(super) fn kept_name(id: &str, snapshot: Option<&StorageSnapshot>) -> String {
    let worktree = snapshot.and_then(|s| s.worktrees.iter().find(|w| w.id == id));
    let repo = worktree.and_then(|w| w.repo_name.as_deref());
    let folder = id.rsplit('/').find(|part| !part.is_empty()).unwrap_or(id);
    match repo {
        Some(repo) if !repo.is_empty() => format!("{repo}/{folder}"),
        _ => folder.to_owned(),
    }
}

fn reason(reason: &str) -> &str {
    match reason {
        "claimed" => "a session uses it again",
        "in_use" => "in use",
        "kept_dirty" => "its uncommitted work could not be saved",
        "not_found" => "already gone",
        "unsafe" => "not safe to remove",
        "error" => "could not be removed",
        other => other,
    }
}

/// Drop the removed items from the snapshot the cleanup started from.
fn drop_removed(app: &mut App, removed: &HashSet<&String>, measured_at: u64) {
    apply_answer(app, measured_at, |snapshot| {
        let cleanup = &mut snapshot.leftover_cleanup;
        cleanup.worktree_ids.retain(|id| !removed.contains(id));
        cleanup
            .broken_worktree_ids
            .retain(|id| !removed.contains(id));
        cleanup.unknown_folders.retain(|f| !removed.contains(&f.id));
        snapshot.worktrees.retain(|w| !removed.contains(&w.id));
        let left = items(snapshot);
        let default_items = left.iter().filter(|item| !item.broken);
        snapshot.leftover_cleanup.reclaimable_bytes = sum(default_items).bytes;
    });
}
