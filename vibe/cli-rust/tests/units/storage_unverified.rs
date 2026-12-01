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
