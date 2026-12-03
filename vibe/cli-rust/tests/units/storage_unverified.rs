//! `/storage` cleanup and folders the server could not verify: tagged, unchecked by default, and out of the suggestion's count.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::server::{Client, StorageSnapshot, StorageUsage};
use vibe_rs::storage_panel::leftovers::{self, items, suggestion_text};
use vibe_rs::storage_panel::review::{review_estimate, suggested_estimate};
use vibe_rs::storage_panel::{handle_key, suggestions, ReviewKind, Target, View};

use crate::support::{render, rows};

const MB: u64 = 1_000_000;

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

/// One leftover worktree and two folders, `big` too large for the server to verify.
fn usage() -> StorageUsage {
    serde_json::from_value(json!({"snapshot": {
        "worktrees": [{"id": "b/old", "path": "/w/b/old", "bytes": 10 * MB, "sessionIds": [], "repoName": "repo"}],
        "leftoverCleanup": {
            "worktreeIds": ["b/old"],
            "unknownFolders": [
                {"id": "b/target", "path": "/w/b/target", "bytes": 5 * MB},
                {"id": "b/big", "path": "/w/b/big", "bytes": 900 * MB, "unverified": true}
            ],
            "reclaimableBytes": 15 * MB
        }
    }}))
    .unwrap()
}

fn snapshot() -> StorageSnapshot {
    usage().snapshot.unwrap()
}

/// The panel open on the cleanup review, reached from its suggestion row.
fn cleanup_review(client: &Arc<Client>) -> App {
    review_from(client, usage())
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

/// A snapshot offering `worktrees` leftover worktrees, `verified` checked folders and `unverified`
/// folders too large to check, 10 MB each.
fn offering(worktrees: usize, verified: usize, unverified: usize) -> StorageUsage {
    let ids = |prefix: &'static str, n: usize| (0..n).map(move |i| format!("b/{prefix}{i}"));
    let rows: Vec<_> = ids("wt", worktrees)
        .map(|id| json!({"id": id, "path": format!("/w/{id}"), "bytes": 10 * MB, "sessionIds": []}))
        .collect();
    let folders: Vec<_> = ids("dir", verified)
        .map(|id| (id, false))
        .chain(ids("big", unverified).map(|id| (id, true)))
        .map(|(id, unverified)| {
            json!({"id": id, "path": format!("/w/{id}"), "bytes": 10 * MB, "unverified": unverified})
        })
        .collect();
    serde_json::from_value(json!({"snapshot": {
        "worktrees": rows,
        "leftoverCleanup": {
            "worktreeIds": ids("wt", worktrees).collect::<Vec<_>>(),
            "unknownFolders": folders,
            "reclaimableBytes": 10 * MB * (worktrees + verified) as u64
        }
    }}))
    .unwrap()
}

/// The cleanup entry as the panel draws it.
fn entry(usage: &StorageUsage) -> String {
    let snapshot = usage.snapshot.as_ref().unwrap();
    let runs = vibe_rs::ui::storage_rows::suggestion(snapshot, ReviewKind::Cleanup, false);
    runs.into_iter().map(|(text, _)| text).collect()
}

#[test]
fn the_cleanup_entry_counts_and_sizes_only_checked_items() {
    let verified = offering(1, 1, 0);
    assert!(leftovers::offered(verified.snapshot.as_ref().unwrap()));
    assert_eq!(
        entry(&verified),
        "Clean up 1 leftover worktree and 1 folder  ·  frees about 20 MB →"
    );
    let mixed = offering(1, 1, 2);
    assert!(leftovers::offered(mixed.snapshot.as_ref().unwrap()));
    assert_eq!(
        entry(&mixed),
        "Clean up 1 leftover worktree and 1 folder  ·  frees about 20 MB →"
    );
}

#[test]
fn folders_too_large_to_check_alone_still_get_an_entry_without_a_size() {
    let one = offering(0, 0, 1);
    assert!(leftovers::offered(one.snapshot.as_ref().unwrap()));
    assert_eq!(entry(&one), "1 folder too large to check  ·  review →");
    let two = offering(0, 0, 2);
    assert_eq!(entry(&two), "2 folders too large to check  ·  review →");
    assert!(!leftovers::offered(
        offering(0, 0, 0).snapshot.as_ref().unwrap()
    ));
}

#[test]
fn the_entry_of_folders_too_large_to_check_opens_the_review_with_them_unticked() {
    let client = Arc::new(Client::stub());
    let app = review_from(&client, offering(0, 0, 1));
    let review = &app.storage.review;
    assert_eq!(review.order, ["b/big0"]);
    assert!(review.selected.is_empty());
}

#[test]
fn the_wire_flag_is_read_and_defaults_to_verified() {
    let snapshot = snapshot();
    let folders = &snapshot.leftover_cleanup.unknown_folders;
    assert!(!folders[0].unverified);
    assert!(folders[1].unverified);
    let all = items(&snapshot);
    assert_eq!(all.iter().filter(|i| i.unverified).count(), 1);
}

#[test]
fn the_suggestion_counts_only_verified_items() {
    let snapshot = snapshot();
    assert_eq!(
        suggestion_text(&snapshot),
        "Clean up 1 leftover worktree and 1 folder"
    );
    let estimate = suggested_estimate(&snapshot, ReviewKind::Cleanup);
    assert_eq!(estimate.bytes, 15 * MB);
}

#[test]
fn the_review_lists_an_unverified_folder_unchecked_until_the_user_checks_it() {
    let client = Arc::new(Client::stub());
    let mut app = cleanup_review(&client);
    let review = &app.storage.review;
    assert_eq!(review.order, ["b/old", "b/target", "b/big"]);
    assert!(!review.selected.contains("b/big"), "unchecked by default");
    let snapshot = snapshot();
    let before = review_estimate(&snapshot, ReviewKind::Cleanup, &review.selected).unwrap();
    assert_eq!(before.bytes, 15 * MB);
    handle_key(&mut app, &client, key(KeyCode::Down));
    handle_key(&mut app, &client, key(KeyCode::Down));
    handle_key(&mut app, &client, key(KeyCode::Char(' ')));
    let review = &app.storage.review;
    assert!(review.selected.contains("b/big"), "the user can check it");
    let after = review_estimate(&snapshot, ReviewKind::Cleanup, &review.selected).unwrap();
    assert_eq!(after.bytes, 915 * MB);
}

#[test]
fn the_review_row_of_an_unverified_folder_says_why() {
    let client = Arc::new(Client::stub());
    let mut app = cleanup_review(&client);
    let screen = rows(&render(120, 30, |f| app.draw(f)));
    let big = screen
        .iter()
        .find(|line| line.contains("/w/b/big"))
        .expect("the folder's row");
    assert!(big.contains("too large to check"), "{big}");
    assert!(big.contains("[ ]"), "{big}");
    let target = screen
        .iter()
        .find(|line| line.contains("/w/b/target"))
        .unwrap();
    assert!(!target.contains("too large to check"), "{target}");
}

#[test]
fn an_unverified_worktree_is_unchecked_by_default_and_excluded_from_suggestion_count() {
    let usage: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "worktrees": [
            {"id": "b/old", "path": "/w/b/old", "bytes": 10 * MB, "sessionIds": [], "repoName": "repo"},
            {"id": "b/huge", "path": "/w/b/huge", "bytes": 500 * MB, "sessionIds": [], "repoName": "repo", "managed": false}
        ],
        "leftoverCleanup": {
            "worktreeIds": ["b/old", "b/huge"],
            "unverifiedWorktreeIds": ["b/huge"],
            "unknownFolders": [],
            "reclaimableBytes": 10 * MB
        }
    }}))
    .unwrap();
    let snapshot = usage.snapshot.as_ref().unwrap();
    let all = items(snapshot);
    assert!(!all[0].unverified);
    assert!(!all[0].unmanaged);
    assert!(all[1].unverified);
    assert!(all[1].unmanaged);
    assert_eq!(suggestion_text(snapshot), "Clean up 1 leftover worktree");
    let client = Arc::new(Client::stub());
    let mut app = review_from(&client, usage);
    assert!(app.storage.review.selected.contains("b/old"));
    assert!(!app.storage.review.selected.contains("b/huge"));
    let screen = rows(&render(120, 30, |f| app.draw(f)));
    let huge = screen
        .iter()
        .find(|line| line.contains("/w/b/huge"))
        .expect("the unmanaged worktree row");
    assert!(huge.contains("not created by Vibe"), "{huge}");
    assert!(huge.contains("too large to check"), "{huge}");
}

#[test]
fn an_unverified_worktree_alone_uses_item_wording() {
    let usage: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "worktrees": [
            {"id": "b/huge", "path": "/w/b/huge", "bytes": 500 * MB, "sessionIds": [], "repoName": "repo", "managed": false}
        ],
        "leftoverCleanup": {
            "worktreeIds": ["b/huge"],
            "unverifiedWorktreeIds": ["b/huge"],
            "unknownFolders": [],
            "reclaimableBytes": 0
        }
    }}))
    .unwrap();
    assert_eq!(
        suggestion_text(usage.snapshot.as_ref().unwrap()),
        "1 item too large to check"
    );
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

    let mixed: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "worktrees": [{"id": "b/broken", "path": "/w/b/broken", "bytes": 25 * MB, "sessionIds": [], "repoName": "repo"}],
        "leftoverCleanup": {
            "worktreeIds": [],
            "brokenWorktreeIds": ["b/broken"],
            "unknownFolders": [{"id": "b/big", "path": "/w/b/big", "bytes": 900 * MB, "unverified": true}],
            "reclaimableBytes": 0
        }
    }}))
    .unwrap();
    assert_eq!(entry(&mixed), "2 items to review in worktrees  ·  review →");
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
