//! `/storage` kept rows name each worktree or folder from the snapshot: the worktree's repository, else its folder.

use serde_json::json;
use vibe_rs::server::{StorageLeftoverKept, StorageSnapshot, StorageUsage};
use vibe_rs::storage_panel::leftovers::kept_text;

fn snapshot() -> StorageSnapshot {
    let usage: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "worktrees": [
            {"id": "b1/scopes", "path": "/w/b1/scopes", "repoName": "dashboard", "sessionIds": []},
            {"id": "b2/scopes", "path": "/w/b2/scopes", "repoName": "santa", "sessionIds": []},
            {"id": "b3/spike", "path": "/w/b3/spike", "sessionIds": []}
        ],
        "leftoverCleanup": {
            "worktreeIds": [],
            "unknownFolders": [{"id": "b1/target", "path": "/w/b1/target", "bytes": 5}],
            "reclaimableBytes": 5
        }
    }}))
    .unwrap();
    usage.snapshot.unwrap()
}

fn kept(ids: &[&str]) -> Vec<StorageLeftoverKept> {
    let kept: Vec<_> = ids
        .iter()
        .map(|id| json!({"id": id, "reason": "in_use"}))
        .collect();
    serde_json::from_value(json!(kept)).unwrap()
}

#[test]
fn a_kept_worktree_is_named_by_its_repository_and_folder() {
    assert_eq!(
        kept_text(
            &kept(&["b1/scopes", "b2/scopes"]),
            Some(&snapshot()),
            ("worktree", "worktrees")
        )
        .as_deref(),
        Some("Kept 2 worktrees: in use (dashboard/scopes, santa/scopes).")
    );
}

#[test]
fn a_folder_or_a_worktree_without_a_repository_shows_its_folder() {
    assert_eq!(
        kept_text(
            &kept(&["b1/target", "b3/spike", "gone/x"]),
            Some(&snapshot()),
            ("item", "items")
        )
        .as_deref(),
        Some("Kept 3 items: in use (target, spike, x).")
    );
    assert_eq!(
        kept_text(&kept(&["b1/scopes"]), None, ("worktree", "worktrees")).as_deref(),
        Some("Kept 1 worktree: in use (scopes).")
    );
}
