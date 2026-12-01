//! `/storage` telemetry says whether a delete or archive came from a row or a review, and a row action records one too.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::server::Client;
use vibe_rs::storage_panel::actions::{Acted, Outcome};
use vibe_rs::storage_panel::{apply_event, handle_key, Action, Event, ReviewKind, View};
use vibe_rs::telemetry::{TelemetryEvent, TELEMETRY_CHANNEL_CAP};

const MB: u64 = 1_000_000;

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

/// A panel over two archived sessions, both suggested for delete, recording telemetry.
fn panel() -> (App, mpsc::Receiver<TelemetryEvent>) {
    let mut app = App::default();
    app.storage.open = true;
    app.storage.usage = serde_json::from_value(json!({"snapshot": {
        "sessions": [
            {"sessionId": "a", "title": "A", "archived": true, "historyBytes": 3 * MB, "deleteBytes": 3 * MB},
            {"sessionId": "b", "title": "B", "historyBytes": 2 * MB, "deleteBytes": 2 * MB}
        ],
        "deleteSuggestion": {"inactiveDays": 30, "sessionIds": ["a"], "reclaimableBytes": 3 * MB},
        "archiveSuggestion": {"inactiveDays": 30, "sessionIds": ["b"], "reclaimableBytes": 0}
    }}))
    .unwrap();
    let (tx, rx) = mpsc::channel(TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);
    (app, rx)
}

fn recorded(rx: &mut mpsc::Receiver<TelemetryEvent>) -> Vec<(&'static str, Value)> {
    std::iter::from_fn(|| rx.try_recv().ok())
        .map(|event| (event.name, json!(event.properties)))
        .collect()
}

fn deleted() -> Event {
    let answer = json!({"removed": ["a"], "kept": [], "removedWorktreeIds": [], "keptWorktrees": [], "freedBytes": 3 * MB});
    Event::Deleted(Ok(serde_json::from_value(answer).unwrap()))
}

/// Highlight the row of `id`, after the suggestion rows.
fn highlight(app: &mut App, client: &Arc<Client>, id: &str) {
    while !matches!(
        vibe_rs::storage_panel::target(app),
        Some(vibe_rs::storage_panel::Target::Session(row)) if row.session.session_id == id
    ) {
        handle_key(app, client, key(KeyCode::Down));
    }
}

#[test]
fn a_row_delete_records_a_bulk_delete_from_the_row() {
    let client = Arc::new(Client::stub());
    let (mut app, mut rx) = panel();
    highlight(&mut app, &client, "a");
    handle_key(&mut app, &client, key(KeyCode::Char('d')));
    handle_key(&mut app, &client, key(KeyCode::Char('y')));
    apply_event(&mut app, &client, deleted());
    let events = recorded(&mut rx);
    let (name, properties) = events.last().expect("a delete event");
    assert_eq!(*name, "vibe.storage_bulk_delete.done");
    assert_eq!(properties["source"], "row");
    assert_eq!(properties["suggested_bucket"], Value::Null);
    assert_eq!(properties["selected_bucket"], "1–10");
    assert_eq!(properties["deleted_bucket"], "1–10");
    assert_eq!(properties["estimated_freed_bucket"], "<1 GB");
    assert_eq!(properties["measured_freed_bucket"], "<1 GB");
}

#[test]
fn a_review_delete_records_its_source_as_review() {
    let client = Arc::new(Client::stub());
    let (mut app, mut rx) = panel();
    app.storage.view = View::Review;
    app.storage.review.kind = ReviewKind::Delete;
    app.storage.review.order = vec!["a".into()];
    app.storage.review.selected = ["a".to_owned()].into_iter().collect();
    handle_key(&mut app, &client, key(KeyCode::Enter));
    handle_key(&mut app, &client, key(KeyCode::Char('y')));
    apply_event(&mut app, &client, deleted());
    let events = recorded(&mut rx);
    let (_, properties) = events.last().expect("a delete event");
    assert_eq!(properties["source"], "review");
    assert_eq!(properties["suggested_bucket"], "1–10");
}

#[test]
fn a_row_archive_records_a_bulk_archive_from_the_row_and_an_unarchive_records_nothing() {
    let client = Arc::new(Client::stub());
    let (mut app, mut rx) = panel();
    highlight(&mut app, &client, "b");
    handle_key(&mut app, &client, key(KeyCode::Char('a')));
    handle_key(&mut app, &client, key(KeyCode::Enter));
    let done = Acted {
        action: Action::Archive,
        session_id: "b".into(),
        outcome: Outcome::Done,
    };
    apply_event(&mut app, &client, Event::Acted(done));
    let events = recorded(&mut rx);
    let (name, properties) = events.last().expect("an archive event");
    assert_eq!(*name, "vibe.storage_bulk_archive.done");
    assert_eq!(properties["source"], "row");
    assert_eq!(properties["suggested_bucket"], Value::Null);
    assert_eq!(properties["archived_bucket"], "1–10");

    highlight(&mut app, &client, "a");
    handle_key(&mut app, &client, key(KeyCode::Char('a')));
    handle_key(&mut app, &client, key(KeyCode::Enter));
    let undone = Acted {
        action: Action::Unarchive,
        session_id: "a".into(),
        outcome: Outcome::Done,
    };
    apply_event(&mut app, &client, Event::Acted(undone));
    assert!(recorded(&mut rx)
        .iter()
        .all(|(name, _)| !name.contains("archive")));
}

#[test]
fn a_review_archive_records_its_source_as_review() {
    let client = Arc::new(Client::stub());
    let (mut app, mut rx) = panel();
    app.storage.view = View::Review;
    app.storage.review.kind = ReviewKind::Archive;
    app.storage.review.order = vec!["b".into()];
    app.storage.review.selected = ["b".to_owned()].into_iter().collect();
    handle_key(&mut app, &client, key(KeyCode::Enter));
    let done = Acted {
        action: Action::Archive,
        session_id: "b".into(),
        outcome: Outcome::Busy,
    };
    apply_event(&mut app, &client, Event::Bulk(vec![done]));
    let events = recorded(&mut rx);
    let (name, properties) = events.last().expect("an archive event");
    assert_eq!(*name, "vibe.storage_bulk_archive.done");
    assert_eq!(properties["source"], "review");
}
