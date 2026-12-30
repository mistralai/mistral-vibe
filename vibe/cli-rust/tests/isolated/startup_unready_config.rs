//! A cold start's unready config applies its settings but keeps the runtime placeholders.

use std::sync::Arc;

use serde_json::json;
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::config;
use vibe_rs::event_handler::apply_startup_event;
use vibe_rs::server::Client;
use vibe_rs::startup::StartupEvent;
use vibe_rs::utils::startup_cache::StartupConfig;

fn banner_text(app: &App) -> String {
    app.view
        .banner
        .view(&app.session.startup_config, None, true, 120)
        .lines()
        .iter()
        .flat_map(|line| line.spans.iter().map(|span| span.content.to_string()))
        .collect()
}

#[tokio::test]
async fn the_unready_config_keeps_the_model_placeholder() {
    let vibe_home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", vibe_home.path());
    let runtime = json!({"runtime": {
        "config": {
            "theme": "ansi-light",
            "enableMouseCapture": false,
            "activeModel": {"displayName": "Mistral Large 4", "thinking": "high"},
            "defaultApprovalPolicy": "ask",
        },
        "contextWindow": 256_000,
    }});
    let unready = StartupConfig::from_runtime("1.0.0", &runtime).unwrap();
    let client = Arc::new(Client::stub());
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let mut app = App::default();

    apply_startup_event(
        &mut app,
        &client,
        &config_tx,
        StartupEvent::Config(Box::new(unready)),
    );

    let config = &app.session.startup_config;
    assert_eq!(config.theme, "ansi-light");
    assert!(!config.enable_mouse_capture);
    assert_eq!(config.active_model, "");
    assert_eq!(config.default_approval_policy, "accept-edits");
    assert_eq!(app.session.tokens.1, 0);
    let banner = banner_text(&app);
    assert!(banner.contains("Loading model\u{2026}"), "{banner}");
    assert!(!banner.contains("Mistral Large 4"), "{banner}");
}
