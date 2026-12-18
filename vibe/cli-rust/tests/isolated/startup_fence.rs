//! Session events delivered during startup wait for the handshake's state and replay past its `eventId`.

use std::sync::Arc;

use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::config;
use vibe_rs::event_handler::{apply_notification, apply_startup_event};
use vibe_rs::server::{Client, HistoryEntry, MessageContent, Notification};
use vibe_rs::startup::{Attach, ConfigRead, Ready, StartupEvent};
use vibe_rs::utils::startup_cache::StartupConfig;

use crate::common::entries::msg;

const SESSION: &str = "s";

fn event(method: &str, event_id: u64, mut params: Value) -> Notification {
    params["sessionId"] = json!(SESSION);
    params["eventId"] = json!(event_id);
    Notification {
        method: method.into(),
        params,
    }
}

fn added(event_id: u64, id: &str, text: &str) -> Notification {
    let entry = msg(id, "assistant", text).completed().json();
    event("history/entryAdded", event_id, json!({"entry": entry}))
}

/// Startup up to `Ready`, the session events in `live` delivered while it runs, and its Vibe home.
fn start(
    state: Value,
    absorbed: Vec<Notification>,
    live: &[Notification],
) -> (App, tempfile::TempDir) {
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    let client = Arc::new(Client::stub());
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let mut app = App::default();
    apply_startup_event(
        &mut app,
        &client,
        &config_tx,
        StartupEvent::Attached(SESSION.into()),
    );
    for notification in live {
        assert!(apply_notification(&mut app, &client, notification));
    }
    let ready = Ready {
        startup_cache: StartupConfig::default(),
        config: ConfigRead::default(),
        state,
        attach: Attach::Resumed(SESSION.into()),
        runtime: json!({"runtime": {}}),
        is_cold_start: false,
        settled: None,
        prepared: None,
        absorbed,
    };
    apply_startup_event(
        &mut app,
        &client,
        &config_tx,
        StartupEvent::Ready(Box::new(ready)),
    );
    (app, home)
}

fn texts(app: &App) -> Vec<String> {
    app.view
        .transcript
        .lines()
        .filter_map(|line| match line.entry {
            HistoryEntry::Message(message) => Some(
                message
                    .content
                    .iter()
                    .filter_map(|block| match block {
                        MessageContent::Text { text } => Some(text.as_str()),
                        _ => None,
                    })
                    .collect(),
            ),
            _ => None,
        })
        .collect()
}

fn running_state() -> Value {
    json!({
        "eventId": 5,
        "session": {"id": SESSION, "title": "Old title", "status": {"activeTurnId": "t1"}},
        "history": [msg("m1", "user", "one").completed().json()],
        "turns": [{"id": "t1", "status": "in_progress"}],
    })
}

#[tokio::test]
async fn a_resumed_turn_s_events_during_startup_apply_past_the_state() {
    let completed = json!({"turn": {"id": "t1", "status": "completed"}});
    // The worktree wait absorbs events first; the event loop keeps the later ones.
    let absorbed = vec![added(4, "m0", "covered"), added(6, "m2", "two")];
    let live = [
        added(7, "m3", "three"),
        event("turn/completed", 8, completed),
    ];
    let (app, _home) = start(running_state(), absorbed, &live);
    // The resume notice follows the conversation.
    assert_eq!(texts(&app), ["one", "two", "three", "Resumed session s."]);
    assert!(
        matches!(app.session.status, Status::Ready),
        "the turn that ended during startup leaves the session ready"
    );
}

#[tokio::test]
async fn a_rename_during_startup_outlives_the_older_state() {
    let patch = json!({"patch": [{"op": "replace", "path": "/title", "value": "New title"}]});
    let (app, _home) = start(
        running_state(),
        Vec::new(),
        &[event("session/updated", 6, patch)],
    );
    let title = vibe_rs::terminal_notifier::title(&app);
    assert!(title.contains("New title"), "{title}");
}

#[tokio::test]
async fn a_rename_the_state_covers_keeps_the_state_s_title() {
    let patch = json!({"patch": [{"op": "replace", "path": "/title", "value": "Stale title"}]});
    let (app, _home) = start(
        running_state(),
        Vec::new(),
        &[event("session/updated", 3, patch)],
    );
    let title = vibe_rs::terminal_notifier::title(&app);
    assert!(title.contains("Old title"), "{title}");
}
