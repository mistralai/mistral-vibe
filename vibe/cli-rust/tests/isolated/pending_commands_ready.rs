//! Ready-event cache writes use an isolated Vibe home.

use std::sync::Arc;

use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::CommandEvent;
use vibe_rs::config;
use vibe_rs::event_handler::apply_startup_event;
use vibe_rs::server::Client;
use vibe_rs::startup::{Attach, ConfigRead, Ready, StartupEvent};
use vibe_rs::utils::startup_cache::StartupConfig;

#[tokio::test]
async fn apply_ready_event_drives_flush_pending() {
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    let mut app = App::default();
    app.session.status = Status::Starting;
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/help".to_owned(),
        ));
    let before = app.view.transcript.revision();

    let (command_tx, _command_rx) = mpsc::channel::<CommandEvent>(8);
    app.command_tx = Some(command_tx);
    app.session.session_id = Some("rs-test".to_owned());

    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = Arc::new(Client::stub());
    let ready = Ready {
        startup_cache: StartupConfig::default(),
        config: ConfigRead::default(),
        state: serde_json::json!({
            "eventId": 0,
            "session": {"id": "rs-test"},
        }),
        attach: Attach::Started,
        runtime: serde_json::json!({"runtime": {}}),
        is_cold_start: true,
        settled: None,
        prepared: None,
        absorbed: Vec::new(),
    };

    apply_startup_event(
        &mut app,
        &client,
        &config_tx,
        StartupEvent::Ready(Box::new(ready)),
    );

    assert!(matches!(app.session.status, Status::Ready));
    assert!(vibe_rs::commands::waiting::next_command(&app).is_none());
    assert!(app.view.transcript.revision() > before);
    assert!(home.path().join("ui_startup_config.json").exists());
}

/// A prompt typed while starting goes behind the resumed session's queue, where the server enqueues it.
#[tokio::test]
async fn a_prompt_typed_while_starting_queues_behind_the_resumed_queue() {
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    let mut app = App::default();
    app.session.status = Status::Starting;
    let client = Arc::new(Client::stub());
    vibe_rs::message_queue::enqueue_prompt(&mut app, &client, "typed".to_owned());
    let typed = app.queue.items[0].message_id.clone();
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let queued = serde_json::json!({"id": "q-1", "entries": [{
        "role": "user", "entryId": "saved", "content": [{"type": "text", "text": "saved"}]
    }]});
    let ready = Ready {
        startup_cache: StartupConfig::default(),
        config: ConfigRead::default(),
        state: serde_json::json!({
            "eventId": 0,
            "session": {"id": "rs-test"},
            "turnQueue": {"paused": true, "items": [queued]},
        }),
        attach: Attach::Started,
        runtime: serde_json::json!({"runtime": {}}),
        is_cold_start: true,
        settled: None,
        prepared: None,
        absorbed: Vec::new(),
    };

    apply_startup_event(
        &mut app,
        &client,
        &config_tx,
        StartupEvent::Ready(Box::new(ready)),
    );

    let order: Vec<&str> = app
        .queue
        .items
        .iter()
        .map(|item| item.message_id.as_str())
        .collect();
    assert_eq!(order, ["saved", typed.as_str()]);
    let rows: Vec<&str> = (0..)
        .map_while(|index| app.view.transcript.entry(index))
        .map(|entry| entry.id)
        .filter(|id| *id == "saved" || *id == typed)
        .collect();
    assert_eq!(rows, ["saved", typed.as_str()]);
}
