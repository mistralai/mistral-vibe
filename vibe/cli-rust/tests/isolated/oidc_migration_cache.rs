//! Isolated VIBE_HOME tests for OIDC soft-migration cache.toml cooldown and telemetry.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use tokio::sync::mpsc;
use vibe_rs::app::{App, Severity};
use vibe_rs::event_loop;
use vibe_rs::oidc_migration::{self, cache, Event, Phase, SignInView};
use vibe_rs::server::{CliAuthMechanism, Client};
use vibe_rs::setup::auth::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use vibe_rs::telemetry::{self, TelemetryEvent};

fn isolated_home() -> tempfile::TempDir {
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    home
}

fn app_with_telemetry() -> (App, mpsc::Receiver<TelemetryEvent>) {
    let mut app = App::default();
    let (tx, rx) = mpsc::channel(16);
    app.telemetry_tx = Some(tx);
    app.set_session_id("sess-1".into());
    app.session.fresh_for_oidc_migration = true;
    (app, rx)
}

#[test]
fn later_and_esc_write_7_day_cooldown_preserving_other_cache_sections() {
    let home = isolated_home();
    let cache_path = home.path().join("cache.toml");
    std::fs::write(&cache_path, "[update_cache]\nlatest_version = \"1.0.0\"\n").unwrap();

    let client = Arc::new(Client::stub());
    let (mut app, mut rx) = app_with_telemetry();
    app.oidc_migration.open = true;
    app.oidc_migration.phase = Phase::Prompt;

    oidc_migration::handle_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE),
    );
    assert!(!app.oidc_migration.open);

    let event = rx.try_recv().expect("later telemetry emitted");
    assert_eq!(event.name, telemetry::event::OIDC_MIGRATION_PROMPT_ACTION);
    assert_eq!(event.properties.get("action"), Some(&json!("later")));
    assert_eq!(event.properties.get("mode"), Some(&json!("soft")));

    let raw = std::fs::read_to_string(&cache_path).unwrap();
    assert!(raw.contains("[update_cache]"));
    assert!(raw.contains("[oidc_migration]"));
    assert!(raw.contains("cooldown_until"));

    let now = vibe_rs::utils::now_unix();
    assert!(cache::is_suppressed(now));
    assert!(cache::is_suppressed(now + cache::COOLDOWN_SECS - 60));
    assert!(!cache::is_suppressed(now + cache::COOLDOWN_SECS + 60));
}

#[test]
fn typing_dismisses_prompt_for_session_without_writing_cooldown() {
    let home = isolated_home();
    let client = Arc::new(Client::stub());
    let (mut app, mut rx) = app_with_telemetry();
    app.oidc_migration.open = true;
    app.oidc_migration.offered_this_session = true;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration
        .list
        .select(oidc_migration::DEFAULT_CHOICE);

    for ch in "fix the failing test".chars() {
        event_loop::route_key(
            &mut app,
            &client,
            KeyEvent::new(KeyCode::Char(ch), KeyModifiers::NONE),
        );
    }
    assert!(!app.oidc_migration.open);
    assert_eq!(app.chat_input.input, "fix the failing test");
    assert!(rx.try_recv().is_err());

    let now = vibe_rs::utils::now_unix();
    assert!(!cache::is_suppressed(now));
    assert!(!home.path().join("cache.toml").exists());
}

#[test]
fn legacy_dismissed_key_in_cache_toml_parses_cleanly_without_suppressing() {
    let home = isolated_home();
    let cache_path = home.path().join("cache.toml");
    std::fs::write(&cache_path, "[oidc_migration]\ndismissed = 1\n").unwrap();

    let now = vibe_rs::utils::now_unix();
    assert!(!cache::is_suppressed(now));

    cache::record_cooldown(now);
    assert!(cache::is_suppressed(now));
    assert!(!cache::is_suppressed(now + cache::COOLDOWN_SECS + 60));
}

#[test]
fn failed_and_cancelled_sign_in_leave_api_key_mechanism_intact_and_record_cooldown() {
    let _home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);

    let (mut app, mut rx) = app_with_telemetry();
    app.oidc_migration.open = true;
    app.oidc_migration.generation = 1;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 1,
            event: SignInEvent::Failed {
                message: "access denied".into(),
                error_type: Some("oidc_error".into()),
                error_reason: Some("access_denied".into()),
            },
        },
    );
    assert!(!app.oidc_migration.open);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(cache::is_suppressed(vibe_rs::utils::now_unix()));
    let event = rx.try_recv().expect("failed outcome telemetry emitted");
    assert_eq!(event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(event.properties.get("outcome"), Some(&json!("failed")));
    assert_eq!(
        event.properties.get("api_key_removal"),
        Some(&json!("skipped"))
    );
    assert_eq!(
        event.properties.get("error_type"),
        Some(&json!("oidc_error"))
    );
    assert_eq!(
        event.properties.get("error_reason"),
        Some(&json!("access_denied"))
    );
    assert_eq!(event.properties.get("mode"), Some(&json!("soft")));
}

#[test]
fn accept_choice_emits_accept_telemetry() {
    let _home = isolated_home();
    let client = Arc::new(Client::stub());
    let (mut app, mut rx) = app_with_telemetry();
    app.oidc_migration.open = true;
    app.oidc_migration.phase = Phase::Prompt;

    oidc_migration::choose(&mut app, &client, 0);

    let event = rx.try_recv().expect("accept telemetry emitted");
    assert_eq!(event.name, telemetry::event::OIDC_MIGRATION_PROMPT_ACTION);
    assert_eq!(event.properties.get("action"), Some(&json!("accept")));
}

#[test]
fn late_oidc_completion_after_cancel_still_rebinds_client_mechanism() {
    let _home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = app_with_telemetry();
    app.oidc_migration.open = true;
    app.oidc_migration.generation = 7;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    // User presses Esc while the final poll is already completing on the server.
    oidc_migration::handle_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE),
    );
    assert!(!app.oidc_migration.open);
    let cancel_event = rx.try_recv().expect("cancelled outcome telemetry emitted");
    assert_eq!(cancel_event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(
        cancel_event.properties.get("outcome"),
        Some(&json!("cancelled"))
    );
    assert_eq!(
        cancel_event.properties.get("api_key_removal"),
        Some(&json!("skipped"))
    );
    assert!(!cancel_event.properties.contains_key("error_type"));
    assert!(!cancel_event.properties.contains_key("error_reason"));

    // Late OidcCompleted for the same generation still rebinds the client so it matches the server.
    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 7,
            event: SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                stored_api_key_removal: None,
                shell_api_key_preserved: false,
                storage_notice: None,
            },
        },
    );
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));
}

#[test]
fn account_mismatch_rollback_stays_on_api_key_records_cooldown_and_warns() {
    let _home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = app_with_telemetry();
    app.oidc_migration.open = true;
    app.oidc_migration.generation = 5;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 5,
            event: SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::ApiKey),
                stored_api_key_removal: Some(StoredApiKeyRemoval::AccountMismatch),
                shell_api_key_preserved: false,
                storage_notice: None,
            },
        },
    );

    assert!(!app.oidc_migration.open);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(cache::is_suppressed(vibe_rs::utils::now_unix()));

    let event = rx
        .try_recv()
        .expect("rolled_back outcome telemetry emitted");
    assert_eq!(event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(event.properties.get("outcome"), Some(&json!("rolled_back")));
    assert_eq!(
        event.properties.get("api_key_removal"),
        Some(&json!("account_mismatch"))
    );

    let last_id = app
        .view
        .transcript
        .entry_count()
        .checked_sub(1)
        .and_then(|i| app.view.transcript.entry(i))
        .expect("warning entry")
        .id
        .to_owned();
    let text = app
        .view
        .transcript
        .entry_raw(&last_id)
        .expect("raw entry")
        .to_string();
    assert!(
        text.contains("different organization") && text.contains("existing API key"),
        "expected rollback message in {text}"
    );

    let notice = app.overlays.notice.as_ref().expect("inline warning notice");
    assert_eq!(notice.severity, Severity::Warning);
    assert_eq!(
        notice.text,
        "Kept your existing API key (different organization)"
    );
}

#[test]
fn late_account_mismatch_rollback_after_cancel_keeps_api_key() {
    let _home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = app_with_telemetry();
    app.oidc_migration.open = true;
    app.oidc_migration.generation = 8;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    oidc_migration::handle_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE),
    );
    let _ = rx.try_recv().expect("cancelled outcome");

    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 8,
            event: SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::ApiKey),
                stored_api_key_removal: Some(StoredApiKeyRemoval::AccountMismatch),
                shell_api_key_preserved: false,
                storage_notice: None,
            },
        },
    );
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(cache::is_suppressed(vibe_rs::utils::now_unix()));
    let event = rx.try_recv().expect("rolled_back outcome");
    assert_eq!(event.properties.get("outcome"), Some(&json!("rolled_back")));
}
