//! `/storage` leftover cleanup: what is offered, the estimate, the rows, the answer racing the server's refresh, and the wire shapes.

use std::collections::HashSet;

use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::server::{
    method, StorageLeftoversCleanParams, StorageLeftoversCleanResponse, StorageSnapshot,
    StorageUsage,
};
use vibe_rs::storage_panel::leftovers::{begin, cleaned, items, kept_text, suggestion_text};
use vibe_rs::storage_panel::model::Estimate;
use vibe_rs::storage_panel::review::{offered, review_estimate, review_order};
use vibe_rs::storage_panel::ReviewKind;
use vibe_rs::ui::storage_rows;

/// Two unclaimed worktrees (one not measured yet), one claimed, and two unknown folders.
fn snapshot() -> StorageSnapshot {
    let usage: StorageUsage = serde_json::from_value(json!({
        "snapshot": {
            "worktrees": [
                {"id": "repo-aaaaaaaaaaaa/old", "path": "/w/repo-aaaaaaaaaaaa/old", "bytes": 1_000, "sessionIds": [], "repoName": "repo", "branch": "old"},
                {"id": "repo-aaaaaaaaaaaa/new", "path": "/w/repo-aaaaaaaaaaaa/new", "bytes": null, "sessionIds": []},
                {"id": "repo-aaaaaaaaaaaa/used", "path": "/w/repo-aaaaaaaaaaaa/used", "bytes": 9_000, "sessionIds": ["s"]}
            ],
            "leftoverCleanup": {
                "worktreeIds": ["repo-aaaaaaaaaaaa/old", "repo-aaaaaaaaaaaa/new"],
                "unknownFolders": [
                    {"id": "repo-aaaaaaaaaaaa/target", "path": "/w/repo-aaaaaaaaaaaa/target", "bytes": 300},
                    {"id": "repo-aaaaaaaaaaaa/tmp", "path": "/w/repo-aaaaaaaaaaaa/tmp", "bytes": 20}
                ],
                "reclaimableBytes": 13_200
            }
        }
    }))
    .unwrap();
    usage.snapshot.unwrap()
}

fn set(ids: &[&str]) -> HashSet<String> {
    ids.iter().map(|id| (*id).to_owned()).collect()
}

fn text(runs: Vec<(String, ratatui::style::Style)>) -> String {
    runs.into_iter().map(|(text, _)| text).collect()
}

#[test]
fn every_leftover_is_offered_worktrees_first_sized_from_the_snapshot() {
    let snapshot = snapshot();
    let order = review_order(&snapshot, ReviewKind::Cleanup, None, false);
    assert_eq!(
        order,
        [
            "repo-aaaaaaaaaaaa/old",
            "repo-aaaaaaaaaaaa/new",
            "repo-aaaaaaaaaaaa/target",
            "repo-aaaaaaaaaaaa/tmp"
        ]
    );
    let items = items(&snapshot);
    assert_eq!(items[0].path, "/w/repo-aaaaaaaaaaaa/old");
    assert_eq!(items[0].bytes, Some(1_000));
    assert!(items[0].worktree && !items[2].worktree);
    assert!(offered(&snapshot, ReviewKind::Cleanup, None));
    assert!(!offered(
        &StorageSnapshot::default(),
        ReviewKind::Cleanup,
        None
    ));
}

#[test]
fn the_estimate_sums_the_selected_items_and_reads_at_least_for_an_unmeasured_worktree() {
    let snapshot = snapshot();
    let estimate = |ids: &[&str]| review_estimate(&snapshot, ReviewKind::Cleanup, &set(ids));
    let picked = estimate(&["repo-aaaaaaaaaaaa/old", "repo-aaaaaaaaaaaa/target"]);
    assert_eq!(
        picked,
        Some(Estimate {
            bytes: 1_300,
            at_least: false
        })
    );
    let unmeasured = estimate(&["repo-aaaaaaaaaaaa/new", "repo-aaaaaaaaaaaa/tmp"]);
    assert_eq!(
        unmeasured,
        Some(Estimate {
            bytes: 20,
            at_least: true
        })
    );
    assert_eq!(
        estimate(&["repo-aaaaaaaaaaaa/used"]),
        Some(Estimate::default())
    );
}

#[test]
fn the_suggestion_names_worktrees_and_folders() {
    let mut snapshot = snapshot();
    let row = text(storage_rows::suggestion(
        &snapshot,
        ReviewKind::Cleanup,
        false,
    ));
    assert_eq!(
        row,
        "Clean up 2 leftover worktrees and 2 folders  ·  frees at least 13 KB →"
    );
    snapshot.leftover_cleanup.worktree_ids.clear();
    assert_eq!(suggestion_text(&snapshot), "Clean up 2 leftover folders");
    snapshot.leftover_cleanup.worktree_ids = vec!["repo-aaaaaaaaaaaa/old".into()];
    snapshot.leftover_cleanup.unknown_folders.clear();
    assert_eq!(suggestion_text(&snapshot), "Clean up 1 leftover worktree");
}

#[test]
fn kept_items_are_grouped_by_reason_in_words() {
    let answer: StorageLeftoversCleanResponse = serde_json::from_value(json!({
        "removed": ["repo-aaaaaaaaaaaa/old"],
        "kept": [
            {"id": "repo-aaaaaaaaaaaa/target", "reason": "in_use"},
            {"id": "repo-aaaaaaaaaaaa/tmp", "reason": "in_use"},
            {"id": "repo-aaaaaaaaaaaa/new", "reason": "kept_dirty"},
            {"id": "repo-aaaaaaaaaaaa/old", "reason": "unsafe"}
        ]
    }))
    .unwrap();
    assert_eq!(
        kept_text(&answer.kept, Some(&snapshot()), ("item", "items")).as_deref(),
        Some("Kept 4 items: in use (target, tmp), its uncommitted work could not be saved (new), not safe to remove (repo/old).")
    );
    assert_eq!(kept_text(&[], None, ("item", "items")), None);
}

#[test]
fn the_clean_request_and_answer_match_the_app_server_protocol() {
    assert_eq!(method::STORAGE_LEFTOVERS_CLEAN, "storage/leftovers/clean");
    let params = StorageLeftoversCleanParams {
        operation_id: "op-1".into(),
        worktree_ids: vec!["w".into()],
        broken_worktree_ids: vec![],
        folder_ids: vec![],
    };
    assert_eq!(
        serde_json::to_value(params).unwrap(),
        json!({"operationId": "op-1", "worktreeIds": ["w"], "folderIds": []})
    );
    let broken_params = StorageLeftoversCleanParams {
        operation_id: "op-2".into(),
        worktree_ids: vec![],
        broken_worktree_ids: vec!["b".into()],
        folder_ids: vec![],
    };
    assert_eq!(
        serde_json::to_value(broken_params).unwrap(),
        json!({"operationId": "op-2", "worktreeIds": [], "brokenWorktreeIds": ["b"], "folderIds": []})
    );
    let older: StorageLeftoversCleanResponse = vibe_rs::utils::json::read(&json!({}));
    assert!(older.removed.is_empty() && older.kept.is_empty());
    let usage: StorageUsage =
        serde_json::from_value(json!({"snapshot": {"leftoverCleanup": null}})).unwrap();
    let cleanup = usage.snapshot.unwrap().leftover_cleanup;
    assert!(cleanup.worktree_ids.is_empty() && cleanup.unknown_folders.is_empty());
}

/// Two leftover worktrees and a folder, measured at `measured_at`.
fn usage(measured_at: u64) -> StorageUsage {
    serde_json::from_value(json!({
        "status": "up_to_date",
        "snapshot": {
            "measuredAt": measured_at,
            "worktrees": [
                {"id": "repo-aaaaaaaaaaaa/old", "path": "/w/repo-aaaaaaaaaaaa/old", "bytes": 1_000, "sessionIds": []},
                {"id": "repo-aaaaaaaaaaaa/kept", "path": "/w/repo-aaaaaaaaaaaa/kept", "bytes": 50, "sessionIds": []}
            ],
            "leftoverCleanup": {
                "worktreeIds": ["repo-aaaaaaaaaaaa/old", "repo-aaaaaaaaaaaa/kept"],
                "unknownFolders": [{"id": "repo-aaaaaaaaaaaa/target", "path": "/w/repo-aaaaaaaaaaaa/target", "bytes": 300}],
                "reclaimableBytes": 1_350
            }
        }
    }))
    .unwrap()
}

/// The `storage/usage/updated` of the scan the server starts after the clean: only `kept` is left.
fn rescanned() -> serde_json::Value {
    json!({
        "status": "up_to_date",
        "complete": true,
        "snapshot": {
            "measuredAt": 2_000,
            "worktrees": [{"id": "repo-aaaaaaaaaaaa/kept", "path": "/w/repo-aaaaaaaaaaaa/kept", "bytes": 50, "sessionIds": []}],
            "leftoverCleanup": {"worktreeIds": ["repo-aaaaaaaaaaaa/kept"], "unknownFolders": [], "reclaimableBytes": 50}
        }
    })
}

/// A panel in the cleanup review with `selected` checked, its clean request sent.
fn cleaning(selected: &[&str]) -> App {
    let mut app = App::default();
    app.storage.open = true;
    app.storage.usage = usage(1_000);
    app.storage.review.kind = ReviewKind::Cleanup;
    app.storage.review.order = review_order(
        &usage(1_000).snapshot.unwrap(),
        ReviewKind::Cleanup,
        None,
        false,
    );
    app.storage.review.selected = set(selected);
    begin(&mut app).unwrap();
    app
}

fn removed(ids: &[&str]) -> Result<StorageLeftoversCleanResponse, String> {
    Ok(serde_json::from_value(json!({"removed": ids, "kept": []})).unwrap())
}

/// What the panel shows once the clean answer and the refresh both arrived, in either order.
fn after_cleanup(update_first: bool) -> (Vec<String>, u64, u64, String) {
    let mut app = cleaning(&["repo-aaaaaaaaaaaa/old", "repo-aaaaaaaaaaaa/target"]);
    let answer = removed(&["repo-aaaaaaaaaaaa/old", "repo-aaaaaaaaaaaa/target"]);
    if update_first {
        vibe_rs::storage_panel::on_updated(&mut app, &rescanned());
        cleaned(&mut app, answer);
    } else {
        cleaned(&mut app, answer);
        vibe_rs::storage_panel::on_updated(&mut app, &rescanned());
    }
    let snapshot = app.storage.usage.snapshot.as_ref().unwrap();
    let row = text(storage_rows::suggestion(
        snapshot,
        ReviewKind::Cleanup,
        false,
    ));
    let ids = items(snapshot).into_iter().map(|item| item.id).collect();
    (
        ids,
        snapshot.leftover_cleanup.reclaimable_bytes,
        snapshot.measured_at,
        row,
    )
}

#[test]
fn the_clean_answer_and_the_refresh_converge_in_either_order() {
    let answer_first = after_cleanup(false);
    assert_eq!(answer_first, after_cleanup(true));
    let expected = (
        vec!["repo-aaaaaaaaaaaa/kept".to_owned()],
        50,
        2_000,
        "Clean up 1 leftover worktree  ·  frees about 50 B →".to_owned(),
    );
    assert_eq!(answer_first, expected);
}

#[test]
fn the_clean_answer_alone_recomputes_what_is_left_from_the_remaining_items() {
    let mut app = cleaning(&["repo-aaaaaaaaaaaa/target"]);
    cleaned(&mut app, removed(&["repo-aaaaaaaaaaaa/target"]));
    let snapshot = app.storage.usage.snapshot.as_ref().unwrap();
    assert!(snapshot.leftover_cleanup.unknown_folders.is_empty());
    assert_eq!(snapshot.leftover_cleanup.reclaimable_bytes, 1_050);
    assert_eq!(snapshot.measured_at, 1_000);
}
