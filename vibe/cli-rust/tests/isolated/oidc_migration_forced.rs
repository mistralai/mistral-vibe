//! Isolated VIBE_HOME tests for forced OIDC migration Esc/cancel/failure flows and outage bypass.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::event_loop;
use vibe_rs::focus::Focus;
use vibe_rs::oidc_migration::{self, Event, MigrationMode, Phase, SignInView};
use vibe_rs::server::{CliAuthMechanism, Client};
use vibe_rs::setup::auth::sign_in_flow::SignInEvent;
use vibe_rs::telemetry::{self, TelemetryEvent};

fn isolated_home() -> tempfile::TempDir {
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    home
}

fn forced_app() -> (App, mpsc::Receiver<TelemetryEvent>) {
    let mut app = App::default();
    let (tx, rx) = mpsc::channel(16);
    app.telemetry_tx = Some(tx);
    app.oidc_migration.open = true;
    app.oidc_migration.offered_this_session = true;
    app.oidc_migration.mode = MigrationMode::Forced;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration.opened_at = None;
    (app, rx)
}

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

fn fail_event(generation: u64, message: &str, error_type: &str, error_reason: &str) -> Event {
    Event {
        generation,
        event: SignInEvent::Failed {
            message: message.into(),
            error_type: Some(error_type.into()),
            error_reason: Some(error_reason.into()),
        },
    }
}

#[test]
fn forced_mode_blocks_typing_paste_and_esc_bypass_and_allows_ctrl_c_exit() {
    let home = isolated_home();
    let client = Arc::new(Client::stub());
    let (mut app, mut rx) = forced_app();
    app.chat_input.input = "draft before overlay".to_owned();
    assert_eq!(app.focus(), Focus::OidcMigration);

    // Typing printable text does not dismiss forced prompt or reach composer.
    for ch in "bypass attempt".chars() {
        assert!(!event_loop::route_key(
            &mut app,
            &client,
            key(KeyCode::Char(ch))
        ));
    }
    assert!(app.oidc_migration.open);
    assert_eq!(app.focus(), Focus::OidcMigration);
    assert_eq!(app.chat_input.input, "draft before overlay");

    // Pasting text does not dismiss forced prompt or reach composer.
    event_loop::route_paste(&mut app, &client, "pasted text".into());
    assert!(app.oidc_migration.open);
    assert_eq!(app.chat_input.input, "draft before overlay");

    // Esc on Phase::Prompt is ignored in forced mode and never writes a cooldown.
    assert!(!event_loop::route_key(&mut app, &client, key(KeyCode::Esc)));
    assert!(app.oidc_migration.open);
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));
    assert!(!home.path().join("cache.toml").exists());

    // Ctrl+C exits cleanly immediately and records quit prompt_action telemetry.
    let exit = event_loop::route_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL),
    );
    assert!(exit);
    let quit = rx.try_recv().expect("quit telemetry");
    assert_eq!(quit.name, telemetry::event::OIDC_MIGRATION_PROMPT_ACTION);
    assert_eq!(quit.properties.get("action"), Some(&json!("quit")));
    assert_eq!(quit.properties.get("mode"), Some(&json!("forced")));
}

#[test]
fn forced_mode_ignores_late_failure_after_esc_cancel_but_still_honors_late_completion() {
    let home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = forced_app();
    app.oidc_migration.generation = 5;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    // User presses Esc during SigningIn: returns to Prompt and emits cancelled outcome.
    oidc_migration::handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(app.oidc_migration.open);
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));
    assert!(!home.path().join("cache.toml").exists());
    let cancelled = rx.try_recv().expect("cancelled telemetry");
    assert_eq!(
        cancelled.properties.get("outcome"),
        Some(&json!("cancelled"))
    );
    let retry_after_cancel = app.oidc_migration.retry_message.clone();

    // A late Failed event from the cancelled generation must not emit duplicate telemetry or clobber the message.
    oidc_migration::apply_event(
        &mut app,
        &client,
        fail_event(5, "late network error", "oidc_error", "network_error"),
    );
    assert!(rx.try_recv().is_err());
    assert_eq!(app.oidc_migration.retry_message, retry_after_cancel);

    // A late OidcCompleted for the same generation still rebinds and closes the forced overlay.
    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 5,
            event: SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                stored_api_key_removal: None,
                shell_api_key_preserved: false,
                storage_notice: None,
            },
        },
    );
    assert!(!app.oidc_migration.open);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));
    let completed = rx.try_recv().expect("completed telemetry");
    assert_eq!(
        completed.properties.get("outcome"),
        Some(&json!("completed"))
    );
}

#[test]
fn forced_mode_bypasses_for_session_after_two_consecutive_unavailable_failures() {
    let home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = forced_app();
    app.oidc_migration.generation = 1;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    // 1st unavailable failure returns to forced prompt with retry message.
    oidc_migration::apply_event(
        &mut app,
        &client,
        fail_event(1, "IdP unreachable", "unexpected_error", "network_error"),
    );
    assert!(app.oidc_migration.is_forced_open());
    assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 1);
    let first = rx.try_recv().expect("first failed telemetry");
    assert_eq!(first.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(first.properties.get("outcome"), Some(&json!("failed")));
    assert_eq!(first.properties.get("mode"), Some(&json!("forced")));
    assert!(!home.path().join("cache.toml").exists());

    // 2nd consecutive unavailable failure closes prompt, writes NO cooldown, warns user, and emits bypassed_unavailable.
    app.oidc_migration.generation = 2;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
    oidc_migration::apply_event(
        &mut app,
        &client,
        fail_event(2, "IdP 503", "unexpected_error", "provider_error"),
    );
    assert!(!app.oidc_migration.open);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(!home.path().join("cache.toml").exists());
    assert!(app.view.transcript.revision() > 0);

    let bypass = rx.try_recv().expect("bypassed_unavailable telemetry");
    assert_eq!(bypass.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(bypass.properties.get("mode"), Some(&json!("forced")));
    assert_eq!(
        bypass.properties.get("outcome"),
        Some(&json!("bypassed_unavailable"))
    );
    assert_eq!(
        bypass.properties.get("error_type"),
        Some(&json!("unexpected_error"))
    );
    assert_eq!(
        bypass.properties.get("error_reason"),
        Some(&json!("provider_error"))
    );
    assert!(rx.try_recv().is_err());
}

#[test]
fn forced_mode_access_denied_resets_counter_while_esc_cancel_preserves_outage_progress() {
    let home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = forced_app();

    // 1 unavailable failure -> counter = 1.
    app.oidc_migration.generation = 1;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
    oidc_migration::apply_event(
        &mut app,
        &client,
        fail_event(1, "timeout", "unexpected_error", "browser_timeout"),
    );
    assert!(app.oidc_migration.is_forced_open());
    assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 1);
    let _ = rx.try_recv().expect("first failure");

    // User declines (access_denied) -> stays forced and resets counter to 0.
    app.oidc_migration.generation = 2;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
    oidc_migration::apply_event(
        &mut app,
        &client,
        fail_event(2, "denied", "oidc_error", "access_denied"),
    );
    assert!(app.oidc_migration.is_forced_open());
    assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 0);
    let denied = rx.try_recv().expect("denied failure");
    assert_eq!(denied.properties.get("outcome"), Some(&json!("failed")));

    // 1 unavailable failure -> counter = 1, then Esc cancels preserve outage progress without bypassing.
    app.oidc_migration.generation = 3;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
    oidc_migration::apply_event(
        &mut app,
        &client,
        fail_event(3, "rpc error", "client_error", "rpc_error"),
    );
    assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 1);
    let _ = rx.try_recv().expect("rpc failure");

    for _ in 0..2 {
        app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
        oidc_migration::handle_key(&mut app, &client, key(KeyCode::Esc));
        assert!(app.oidc_migration.is_forced_open());
        assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 1);
        let cancelled = rx.try_recv().expect("cancelled");
        assert_eq!(
            cancelled.properties.get("outcome"),
            Some(&json!("cancelled"))
        );
    }

    // Next unavailable failure reaches the 2-failure threshold and bypasses for this session.
    app.oidc_migration.generation = 4;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
    oidc_migration::apply_event(
        &mut app,
        &client,
        fail_event(
            4,
            "callback bind",
            "unexpected_error",
            "callback_bind_error",
        ),
    );
    assert!(!app.oidc_migration.open);
    let bypass = rx
        .try_recv()
        .expect("bypassed_unavailable after esc cancel");
    assert_eq!(
        bypass.properties.get("outcome"),
        Some(&json!("bypassed_unavailable"))
    );
    assert!(!home.path().join("cache.toml").exists());
}
