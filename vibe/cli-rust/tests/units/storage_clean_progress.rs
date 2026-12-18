//! Unit tests for leftover cleanup progress formatting, notifications, key handling, and cancellation.

use std::collections::HashSet;

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::App;
use vibe_rs::server::{
    StorageLeftoversCleanProgress, StorageLeftoversCleanResponse, StorageSnapshot, StorageUsage,
};
use vibe_rs::storage_panel::clean_progress::{self, format_busy};
use vibe_rs::storage_panel::leftovers::{begin, cleaned};
use vibe_rs::storage_panel::review::review_order;
use vibe_rs::storage_panel::{apply_event, handle_key, on_clean_progress, open, Event, ReviewKind};

use crate::support::{key, stub};

fn usage() -> StorageUsage {
    serde_json::from_value(json!({
        "status": "up_to_date",
        "snapshot": {
            "measuredAt": 1_000,
            "worktrees": [
                {"id": "repo-aaaaaaaaaaaa/old", "repoName": "dashboard", "path": "/w/repo-aaaaaaaaaaaa/old", "bytes": 1_000, "sessionIds": []}
            ],
            "leftoverCleanup": {
                "worktreeIds": ["repo-aaaaaaaaaaaa/old"],
                "unknownFolders": [{"id": "repo-aaaaaaaaaaaa/target", "path": "/w/repo-aaaaaaaaaaaa/target", "bytes": 300}],
                "reclaimableBytes": 1_300
            }
        }
    }))
    .unwrap()
}

fn app_cleaning() -> (App, String) {
    let mut app = App::default();
    app.storage.open = true;
    app.storage.usage = usage();
    app.storage.review.kind = ReviewKind::Cleanup;
    let snapshot = app.storage.usage.snapshot.as_ref().unwrap();
    app.storage.review.order = review_order(snapshot, ReviewKind::Cleanup, None, false);
    app.storage.review.selected = HashSet::from([
        "repo-aaaaaaaaaaaa/old".to_owned(),
        "repo-aaaaaaaaaaaa/target".to_owned(),
    ]);
    let params = begin(&mut app).unwrap();
    (app, params.operation_id)
}

fn progress_msg(
    operation_id: &str,
    phase: &str,
    idx: u64,
    item_id: Option<&str>,
    entries: u64,
) -> Value {
    json!({
        "operationId": operation_id, "phase": phase, "itemIndex": idx, "itemCount": 2,
        "itemId": item_id, "entriesChecked": entries
    })
}

fn checking(operation_id: &str, entries: u64) -> Value {
    progress_msg(
        operation_id,
        "checking",
        1,
        Some("repo-aaaaaaaaaaaa/old"),
        entries,
    )
}

#[test]
fn formats_progress_phases_with_counts_and_commas() {
    let snapshot: StorageSnapshot = usage().snapshot.unwrap();
    let checking = StorageLeftoversCleanProgress {
        operation_id: "op-1".into(),
        phase: "checking".into(),
        item_index: 1,
        item_count: 2,
        item_id: Some("repo-aaaaaaaaaaaa/old".into()),
        entries_checked: 42_500,
        removed_count: 0,
        kept_count: 0,
    };
    assert_eq!(
        format_busy(&checking, Some(&snapshot)),
        "Checking 1/2: dashboard/old (42,500 files checked)…"
    );
    let single = StorageLeftoversCleanProgress {
        entries_checked: 1,
        ..checking.clone()
    };
    assert_eq!(
        format_busy(&single, Some(&snapshot)),
        "Checking 1/2: dashboard/old (1 file checked)…"
    );
    let removing = StorageLeftoversCleanProgress {
        phase: "removing".into(),
        item_id: Some("repo-aaaaaaaaaaaa/target".into()),
        item_index: 2,
        entries_checked: 0,
        ..checking.clone()
    };
    assert_eq!(
        format_busy(&removing, Some(&snapshot)),
        "Removing 2/2: target…"
    );
    let finishing = StorageLeftoversCleanProgress {
        phase: "finishing".into(),
        item_index: 0,
        item_id: None,
        ..checking
    };
    assert_eq!(
        format_busy(&finishing, Some(&snapshot)),
        "Freeing disk space…"
    );
}

#[test]
fn progress_notifications_match_operation_id_and_ignore_idle_or_foreign() {
    let mut idle = App::default();
    on_clean_progress(&mut idle, &checking("op-foreign", 500));
    assert!(idle.storage.busy.is_none());

    let (mut app, op_id) = app_cleaning();
    assert!(clean_progress::cancellable(&app));

    // Foreign or empty operationId is ignored.
    on_clean_progress(&mut app, &checking("", 10));
    on_clean_progress(&mut app, &checking("op-other", 10));
    assert_eq!(app.storage.busy.as_deref(), Some("Cleaning up 2 items…"));

    // Matching operationId updates busy line; foreign events stay ignored.
    on_clean_progress(&mut app, &checking(&op_id, 1500));
    assert_eq!(
        app.storage.busy.as_deref(),
        Some("Checking 1/2: dashboard/old (1,500 files checked)…")
    );
    on_clean_progress(
        &mut app,
        &progress_msg(
            "op-other",
            "removing",
            2,
            Some("repo-aaaaaaaaaaaa/target"),
            0,
        ),
    );
    assert_eq!(
        app.storage.busy.as_deref(),
        Some("Checking 1/2: dashboard/old (1,500 files checked)…")
    );

    // Finishing phase disables cancel.
    on_clean_progress(&mut app, &progress_msg(&op_id, "finishing", 0, None, 0));
    assert_eq!(app.storage.busy.as_deref(), Some("Freeing disk space…"));
    assert!(!clean_progress::cancellable(&app));
}

#[test]
fn c_cancels_cleanup_and_handles_false_error_and_stale_results() {
    let client = stub();
    let (mut app, op_id) = app_cleaning();
    on_clean_progress(&mut app, &checking(&op_id, 900));

    handle_key(&mut app, &client, key(KeyCode::Char('c')));
    assert!(!clean_progress::cancellable(&app));
    assert_eq!(app.storage.busy.as_deref(), Some("Cancelling cleanup…"));
    on_clean_progress(&mut app, &checking(&op_id, 1200));
    assert_eq!(app.storage.busy.as_deref(), Some("Cancelling cleanup…"));

    // Stale operation_id is ignored.
    apply_event(
        &mut app,
        &client,
        Event::CleanCancelResult {
            operation_id: "op-stale".into(),
            result: Err("stale".into()),
        },
    );
    assert_eq!(app.storage.busy.as_deref(), Some("Cancelling cleanup…"));

    // Ok(false) and Err both restore last_busy and re-enable `c`.
    for outcome in [Ok(false), Err("disconnected".into())] {
        if clean_progress::cancellable(&app) {
            handle_key(&mut app, &client, key(KeyCode::Char('c')));
        }
        apply_event(
            &mut app,
            &client,
            Event::CleanCancelResult {
                operation_id: op_id.clone(),
                result: outcome,
            },
        );
        assert!(clean_progress::cancellable(&app));
        assert_eq!(
            app.storage.busy.as_deref(),
            Some("Checking 1/2: dashboard/old (1,200 files checked)…")
        );
    }

    // Esc closes panel while keeping cleanup running.
    handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(!app.storage.open);
    assert!(app.storage.busy.is_some());
}

#[test]
fn c_is_ignored_when_busy_with_non_cleanup_action() {
    let client = stub();
    let mut app = App::default();
    app.storage.open = true;
    app.storage.busy = Some("Archiving 1 session…".to_owned());
    handle_key(&mut app, &client, key(KeyCode::Char('c')));
    assert_eq!(app.storage.busy.as_deref(), Some("Archiving 1 session…"));
}

#[test]
fn late_progress_from_finished_run_is_ignored_on_subsequent_run() {
    let (mut app, first_op) = app_cleaning();
    cleaned(
        &mut app,
        Ok(serde_json::from_value(json!({"removed": [], "kept": [], "cancelled": false})).unwrap()),
    );
    assert!(!clean_progress::cancellable(&app));

    let second_op = begin(&mut app).unwrap().operation_id;
    assert_ne!(first_op, second_op);
    on_clean_progress(&mut app, &checking(&first_op, 999));
    assert_eq!(app.storage.busy.as_deref(), Some("Cleaning up 2 items…"));
    on_clean_progress(&mut app, &checking(&second_op, 25));
    assert_eq!(
        app.storage.busy.as_deref(),
        Some("Checking 1/2: dashboard/old (25 files checked)…")
    );
}

#[test]
fn cancelled_and_partially_cancelled_cleans_update_snapshot_accurately() {
    let (mut app, _) = app_cleaning();
    let empty: StorageLeftoversCleanResponse =
        serde_json::from_value(json!({"removed": [], "kept": [], "cancelled": true})).unwrap();
    cleaned(&mut app, Ok(empty));
    assert!(app.storage.busy.is_none());
    assert_eq!(
        app.storage
            .usage
            .snapshot
            .as_ref()
            .unwrap()
            .leftover_cleanup
            .worktree_ids,
        vec!["repo-aaaaaaaaaaaa/old"]
    );

    begin(&mut app).unwrap();
    let partial: StorageLeftoversCleanResponse = serde_json::from_value(json!({
        "removed": ["repo-aaaaaaaaaaaa/old"], "kept": [], "cancelled": true
    }))
    .unwrap();
    cleaned(&mut app, Ok(partial));
    let cleanup = &app
        .storage
        .usage
        .snapshot
        .as_ref()
        .unwrap()
        .leftover_cleanup;
    assert!(cleanup.worktree_ids.is_empty());
    assert_eq!(cleanup.unknown_folders.len(), 1);
    assert_eq!(cleanup.reclaimable_bytes, 300);
}

#[test]
fn esc_then_reopen_shows_running_cleanup_progress_and_allows_cancel() {
    let client = stub();
    let (mut app, op_id) = app_cleaning();
    handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(!app.storage.open);
    on_clean_progress(&mut app, &checking(&op_id, 400));
    open(&mut app, &client);
    assert!(app.storage.open && app.overlays.notice.is_none());
    assert_eq!(
        app.storage.busy.as_deref(),
        Some("Checking 1/2: dashboard/old (400 files checked)…")
    );
    handle_key(&mut app, &client, key(KeyCode::Char('c')));
    assert_eq!(app.storage.busy.as_deref(), Some("Cancelling cleanup…"));
    assert!(!clean_progress::cancellable(&app));
}
