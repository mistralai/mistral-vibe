//! `/storage` while busy: Esc closes the panel and the action keeps running, its rows still land, and `/storage` waits for it.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::server::{Client, StorageUsage};
use vibe_rs::storage_panel::actions::{Acted, Outcome};
use vibe_rs::storage_panel::{
    apply_event, close, handle_key, open, Action, Event, ReviewKind, View,
};

use crate::support::messages;

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

/// An archive review over `a` and `b`, both checked.
fn reviewing() -> App {
    let usage: StorageUsage = serde_json::from_value(json!({"snapshot": {
        "sessions": [{"sessionId": "a", "title": "A"}, {"sessionId": "b", "title": "B"}],
        "archiveSuggestion": {"inactiveDays": 30, "sessionIds": ["a", "b"], "reclaimableBytes": 0}
    }}))
    .unwrap();
    let mut app = App::default();
    app.storage.open = true;
    app.storage.usage = usage;
    app.storage.view = View::Review;
    app.storage.review.kind = ReviewKind::Archive;
    app.storage.review.order = vec!["a".into(), "b".into()];
    app.storage.review.selected = ["a", "b"].iter().map(|id| (*id).to_owned()).collect();
    app
}

fn acted(id: &str, outcome: Outcome) -> Acted {
    Acted {
        action: Action::Archive,
        session_id: id.to_owned(),
        outcome,
    }
}

#[test]
fn a_bulk_archive_that_finishes_after_its_scan_leaves_no_busy_line() {
    let client = Arc::new(Client::stub());
    let mut app = reviewing();
    handle_key(&mut app, &client, key(KeyCode::Enter));
    assert!(app.storage.busy.is_some(), "Enter starts the archive");
    let done = vec![acted("a", Outcome::Done), acted("b", Outcome::Done)];
    apply_event(&mut app, &client, Event::Bulk(done));
    assert!(app.storage.busy.is_some(), "the scan that measures it runs");
    handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(!app.storage.open);
    assert_eq!(app.storage.busy, None);
}

#[test]
fn a_bulk_archive_with_every_session_refused_leaves_no_busy_line() {
    let client = Arc::new(Client::stub());
    let mut app = reviewing();
    handle_key(&mut app, &client, key(KeyCode::Enter));
    let refused = vec![acted("a", Outcome::Busy), acted("b", Outcome::Busy)];
    apply_event(&mut app, &client, Event::Bulk(refused));
    assert!(!app.storage.open);
    assert_eq!(app.storage.busy, None);
}

#[test]
fn closing_an_idle_panel_clears_a_stale_busy_line() {
    let mut app = reviewing();
    app.storage.busy = Some("Archiving 2 sessions…".into());
    close(&mut app);
    assert_eq!(app.storage.busy, None);
}

/// The conversation's rows, unescaped back to plain text.
fn texts(app: &App) -> Vec<String> {
    messages(app)
        .into_iter()
        .map(|(_, text)| text.replace('\\', ""))
        .collect()
}

fn panel(usage: serde_json::Value) -> App {
    let mut app = App::default();
    app.storage.open = true;
    app.storage.usage = serde_json::from_value(usage).unwrap();
    app
}

fn deleted(removed: &[&str]) -> Event {
    let answer = json!({"removed": removed, "kept": [], "removedWorktreeIds": [], "keptWorktrees": [], "freedBytes": 1_000_000});
    Event::Deleted(Ok(serde_json::from_value(answer).unwrap()))
}

#[test]
fn esc_during_a_single_delete_closes_the_panel_and_its_result_still_lands() {
    let client = Arc::new(Client::stub());
    let mut app = panel(json!({"snapshot": {
        "sessions": [{"sessionId": "a", "title": "A", "deleteBytes": 1_000_000}]
    }}));
    handle_key(&mut app, &client, key(KeyCode::Char('d')));
    handle_key(&mut app, &client, key(KeyCode::Char('y')));
    assert!(app.storage.busy.is_some(), "the delete runs");
    handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(!app.storage.open, "Esc closes the panel");
    assert!(app.storage.busy.is_some(), "the delete keeps running");
    apply_event(&mut app, &client, deleted(&["a"]));
    assert_eq!(app.storage.busy, None);
    assert!(
        texts(&app)
            .iter()
            .any(|t| t == "Deleted \"A\". Freed about 1 MB."),
        "{:?}",
        texts(&app)
    );
}

#[test]
fn esc_during_a_single_archive_keeps_it_pending_until_its_answer() {
    let client = Arc::new(Client::stub());
    let mut app = panel(json!({"snapshot": {"sessions": [{"sessionId": "a", "title": "A"}]}}));
    handle_key(&mut app, &client, key(KeyCode::Char('a')));
    handle_key(&mut app, &client, key(KeyCode::Enter));
    handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(!app.storage.open);
    assert!(
        app.storage.busy.is_some(),
        "a closed panel keeps the archive's busy line"
    );
    open(&mut app, &client);
    assert!(!app.storage.open, "/storage waits for the running archive");
    let notice = app.overlays.notice.as_ref().map(|n| n.text.clone());
    assert_eq!(
        notice.as_deref(),
        Some("Storage is still working on the last action…")
    );
    apply_event(&mut app, &client, Event::Acted(acted("a", Outcome::Done)));
    assert_eq!(app.storage.busy, None);
    assert!(
        texts(&app).iter().any(|t| t.starts_with("Archived \"A\".")),
        "{:?}",
        texts(&app)
    );
}

#[test]
fn esc_during_the_first_phase_of_a_bulk_archive_writes_its_rows_without_waiting_for_a_scan() {
    let client = Arc::new(Client::stub());
    let mut app = reviewing();
    handle_key(&mut app, &client, key(KeyCode::Enter));
    handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(
        !app.storage.open,
        "Esc closes the panel while the archives run"
    );
    let done = vec![acted("a", Outcome::Done), acted("b", Outcome::Done)];
    apply_event(&mut app, &client, Event::Bulk(done));
    assert_eq!(
        app.storage.busy, None,
        "a closed panel does not wait for the scan"
    );
    assert!(
        texts(&app)
            .iter()
            .any(|t| t.starts_with("Archived 2 sessions.")),
        "{:?}",
        texts(&app)
    );
}

#[test]
fn storage_reopens_onto_a_pending_cleanup_without_starting_a_new_read() {
    let client = Arc::new(Client::stub());
    let mut app = panel(json!({"snapshot": {
        "worktrees": [{"id": "r-aaaaaaaaaaaa/w", "path": "/w", "bytes": 5, "sessionIds": []}],
        "leftoverCleanup": {"worktreeIds": ["r-aaaaaaaaaaaa/w"], "unknownFolders": [], "reclaimableBytes": 5}
    }}));
    app.storage.view = View::Review;
    app.storage.review.kind = ReviewKind::Cleanup;
    app.storage.review.order = vec!["r-aaaaaaaaaaaa/w".into()];
    app.storage.review.selected = app.storage.review.order.iter().cloned().collect();
    handle_key(&mut app, &client, key(KeyCode::Enter));
    handle_key(&mut app, &client, key(KeyCode::Char('y')));
    handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(!app.storage.open);
    open(&mut app, &client);
    assert!(app.storage.open);
    assert!(app.storage.busy.is_some());
    assert!(app.overlays.notice.is_none());
}

#[test]
fn a_single_archive_answered_after_the_panel_closed_writes_its_row_and_leaves_the_numbers() {
    let client = Arc::new(Client::stub());
    let mut app = panel(json!({"snapshot": {
        "sessions": [{"sessionId": "a", "title": "A"}],
        "archiveSuggestion": {"inactiveDays": 30, "sessionIds": ["a"], "reclaimableBytes": 0}
    }}));
    handle_key(&mut app, &client, key(KeyCode::Down));
    handle_key(&mut app, &client, key(KeyCode::Char('a')));
    handle_key(&mut app, &client, key(KeyCode::Enter));
    handle_key(&mut app, &client, key(KeyCode::Esc));
    apply_event(&mut app, &client, Event::Acted(acted("a", Outcome::Done)));
    assert!(
        texts(&app).iter().any(|t| t.starts_with("Archived \"A\".")),
        "{:?}",
        texts(&app)
    );
    let snapshot = app.storage.usage.snapshot.as_ref().unwrap();
    assert_eq!(
        snapshot.archive_suggestion.session_ids,
        ["a"],
        "a closed panel keeps its numbers"
    );
    assert!(!snapshot.sessions[0].archived);
}
