//! `/storage` broken worktrees in cleanup: tagged, unchecked by default, and out of the suggestion's count.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::server::{Client, StorageUsage};
use vibe_rs::storage_panel::leftovers;
use vibe_rs::storage_panel::review::suggested_estimate;
use vibe_rs::storage_panel::{handle_key, suggestions, ReviewKind, Target, View};

use crate::support::{render, rows};

const MB: u64 = 1_000_000;

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

fn review_from(client: &Arc<Client>, usage: StorageUsage) -> App {
    let mut app = App::default();
    app.storage.open = true;
    app.storage.usage = usage;
    assert!(
        suggestions(&app).contains(&ReviewKind::Cleanup),
        "the panel lists the cleanup entry"
    );
    while !matches!(
        vibe_rs::storage_panel::target(&app),
        Some(Target::Suggestion(ReviewKind::Cleanup))
    ) {
        handle_key(&mut app, client, key(KeyCode::Down));
    }
    handle_key(&mut app, client, key(KeyCode::Enter));
    assert!(app.storage.view == View::Review);
    app
}

fn entry(usage: &StorageUsage) -> String {
    let snapshot = usage.snapshot.as_ref().unwrap();
    let runs = vibe_rs::ui::storage_rows::suggestion(snapshot, ReviewKind::Cleanup, false);
    runs.into_iter().map(|(text, _)| text).collect()
}

#[test]
fn broken_worktrees_are_unchecked_tagged_and_removed_when_selected() {
    let broken_usage: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "worktrees": [
            {"id": "b/old", "path": "/w/b/old", "bytes": 10 * MB, "sessionIds": [], "repoName": "repo"},
            {"id": "b/broken", "path": "/w/b/broken", "bytes": 25 * MB, "sessionIds": [], "repoName": "repo"}
        ],
        "leftoverCleanup": {
            "worktreeIds": ["b/old"],
            "brokenWorktreeIds": ["b/broken"],
            "unknownFolders": [],
            "reclaimableBytes": 10 * MB
        }
    }}))
    .unwrap();
    let snap = broken_usage.snapshot.as_ref().unwrap();
    assert_eq!(
        entry(&broken_usage),
        "Clean up 1 leftover worktree  ·  frees about 10 MB →"
    );
    assert_eq!(suggested_estimate(snap, ReviewKind::Cleanup).bytes, 10 * MB);

    let client = Arc::new(Client::stub());
    let mut app = review_from(&client, broken_usage);
    assert_eq!(app.storage.review.order, ["b/old", "b/broken"]);
    assert!(app.storage.review.selected.contains("b/old"));
    assert!(!app.storage.review.selected.contains("b/broken"));

    let screen = rows(&render(140, 30, |f| app.draw(f)));
    assert!(screen.iter().any(|l| l.contains("Broken worktrees")));
    assert!(screen.iter().any(|l| l.contains("without saving to git")));
    let broken_row = screen
        .iter()
        .find(|l| l.contains("/w/b/broken"))
        .expect("broken row");
    assert!(broken_row.contains("[ ]"), "{broken_row}");
    assert!(
        broken_row.contains("broken · not saved to git"),
        "{broken_row}"
    );

    handle_key(&mut app, &client, key(KeyCode::Down));
    handle_key(&mut app, &client, key(KeyCode::Char(' ')));
    assert!(app.storage.review.selected.contains("b/broken"));
    let params = leftovers::begin(&mut app).expect("clean params");
    assert_eq!(params.worktree_ids, ["b/old"]);
    assert_eq!(params.broken_worktree_ids, ["b/broken"]);
}

#[test]
fn broken_worktrees_alone_get_a_review_entry_without_a_size() {
    let broken_only: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "worktrees": [{"id": "b/broken", "path": "/w/b/broken", "bytes": 25 * MB, "sessionIds": [], "repoName": "repo"}],
        "leftoverCleanup": {
            "worktreeIds": [],
            "brokenWorktreeIds": ["b/broken"],
            "unknownFolders": [],
            "reclaimableBytes": 0
        }
    }}))
    .unwrap();
    assert!(leftovers::offered(broken_only.snapshot.as_ref().unwrap()));
    assert_eq!(
        entry(&broken_only),
        "1 broken worktree to review  ·  review →"
    );
}

#[test]
fn deleting_a_session_drops_its_removed_broken_worktree_from_leftover_cleanup() {
    let usage: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "measuredAt": 1_000,
        "sessions": [
            {"sessionId": "s1", "title": "Old", "archived": true, "historyBytes": 10, "deleteBytes": 10}
        ],
        "worktrees": [
            {"id": "b/broken", "path": "/w/b/broken", "bytes": 25 * MB, "sessionIds": ["s1"], "repoName": "repo"}
        ],
        "leftoverCleanup": {
            "worktreeIds": [],
            "brokenWorktreeIds": ["b/broken"],
            "unknownFolders": [],
            "reclaimableBytes": 0
        }
    }}))
    .unwrap();
    let mut app = App::default();
    app.storage.open = true;
    app.storage.usage = usage;
    let _ = vibe_rs::storage_panel::delete::begin(&mut app, Some(("s1".into(), "Old".into())));
    let answer: vibe_rs::server::StorageSessionsDeleteResponse = serde_json::from_value(json!({
        "removed": ["s1"],
        "kept": [],
        "removedWorktreeIds": ["b/broken"],
        "keptWorktrees": [],
        "freedBytes": 25 * MB
    }))
    .unwrap();
    vibe_rs::storage_panel::delete::deleted(&mut app, Ok(answer));

    let snap = app.storage.usage.snapshot.as_ref().unwrap();
    assert!(snap.leftover_cleanup.broken_worktree_ids.is_empty());
    assert!(!leftovers::offered(snap));
}

#[test]
fn refreshing_an_open_review_deselects_and_reorders_a_newly_broken_worktree() {
    let initial: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "measuredAt": 1_000,
        "worktrees": [
            {"id": "b/first", "path": "/w/b/first", "bytes": 10 * MB, "sessionIds": [], "repoName": "repo"},
            {"id": "b/second", "path": "/w/b/second", "bytes": 20 * MB, "sessionIds": [], "repoName": "repo"}
        ],
        "leftoverCleanup": {
            "worktreeIds": ["b/first", "b/second"],
            "brokenWorktreeIds": [],
            "unknownFolders": [],
            "reclaimableBytes": 30 * MB
        }
    }}))
    .unwrap();
    let client = Arc::new(Client::stub());
    let mut app = review_from(&client, initial);
    assert_eq!(app.storage.review.order, ["b/first", "b/second"]);
    assert!(app.storage.review.selected.contains("b/first"));

    let updated: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "measuredAt": 2_000,
        "worktrees": [
            {"id": "b/first", "path": "/w/b/first", "bytes": 10 * MB, "sessionIds": [], "repoName": "repo"},
            {"id": "b/second", "path": "/w/b/second", "bytes": 20 * MB, "sessionIds": [], "repoName": "repo"}
        ],
        "leftoverCleanup": {
            "worktreeIds": ["b/second"],
            "brokenWorktreeIds": ["b/first"],
            "unknownFolders": [],
            "reclaimableBytes": 20 * MB
        }
    }}))
    .unwrap();
    vibe_rs::storage_panel::replace(&mut app, updated);

    assert_eq!(app.storage.review.order, ["b/second", "b/first"]);
    assert!(app.storage.review.selected.contains("b/second"));
    assert!(
        !app.storage.review.selected.contains("b/first"),
        "newly broken worktree must be deselected on refresh"
    );
}
