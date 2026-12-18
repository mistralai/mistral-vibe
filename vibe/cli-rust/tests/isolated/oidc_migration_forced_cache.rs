//! Isolated VIBE_HOME tests for forced OIDC migration cooldown, cancel, and SelectTenant guards.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::event_loop;
use vibe_rs::oidc_migration::{self, cache, Event, MigrationMode, Phase, SignInView};
use vibe_rs::server::{CliAuthMechanism, Client};
use vibe_rs::setup::auth::oidc::OidcTenantOption;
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

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

fn tenant(id: &str, name: &str) -> OidcTenantOption {
    OidcTenantOption {
        organization_id: format!("org-{id}"),
        organization_name: name.into(),
        workspace_id: format!("ws-{id}"),
        workspace_name: "Default".into(),
    }
}

#[test]
fn forced_mode_ignores_existing_7_day_cooldown_in_cache() {
    let _home = isolated_home();
    let now = vibe_rs::utils::now_unix();
    cache::record_cooldown(now);
    assert!(cache::is_suppressed(now));

    let (app, _rx) = app_with_telemetry();
    let soft = json!({ "offerOidcMigration": true, "oidcMigrationMode": "soft" });
    let forced = json!({ "offerOidcMigration": true, "oidcMigrationMode": "forced" });
    assert!(!oidc_migration::should_offer(&app, &soft, true, now));
    assert!(oidc_migration::should_offer(&app, &forced, true, now));
}

#[test]
fn forced_mode_failure_and_cancel_return_to_prompt_without_cooldown_or_session_bypass() {
    let home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = app_with_telemetry();
    app.oidc_migration.open = true;
    app.oidc_migration.mode = MigrationMode::Forced;
    app.oidc_migration.generation = 1;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    // Failure returns cleanly to forced prompt, preserves API key, writes no cooldown, emits closed-vocabulary telemetry.
    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 1,
            event: SignInEvent::Failed {
                message: "access denied for user@example.com".into(),
                error_type: Some("oidc_error".into()),
                error_reason: Some("access_denied".into()),
            },
        },
    );
    assert!(app.oidc_migration.open && matches!(app.oidc_migration.phase, Phase::Prompt));
    assert!(app
        .oidc_migration
        .retry_message
        .as_deref()
        .is_some_and(|m| m.contains("Press Enter to retry")));
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(!home.path().join("cache.toml").exists());

    let fail_event = rx.try_recv().expect("failed telemetry");
    assert_eq!(fail_event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(fail_event.properties.get("mode"), Some(&json!("forced")));
    assert_eq!(fail_event.properties.get("outcome"), Some(&json!("failed")));
    assert_eq!(
        fail_event.properties.get("error_reason"),
        Some(&json!("access_denied"))
    );
    assert!(!serde_json::to_string(&fail_event.properties)
        .unwrap()
        .contains("user@example.com"));

    // Cancelling via Esc during SigningIn returns to forced prompt instead of dropping into session.
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
    oidc_migration::handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(app.oidc_migration.open && matches!(app.oidc_migration.phase, Phase::Prompt));
    assert!(app
        .oidc_migration
        .retry_message
        .as_deref()
        .is_some_and(|m| m.contains("Sign-in cancelled")));
    assert!(!home.path().join("cache.toml").exists());

    let cancel_event = rx.try_recv().expect("cancelled telemetry");
    assert_eq!(cancel_event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(cancel_event.properties.get("mode"), Some(&json!("forced")));
    assert_eq!(
        cancel_event.properties.get("outcome"),
        Some(&json!("cancelled"))
    );
}

#[test]
fn forced_select_tenant_handles_late_event_typing_paste_missing_channel_and_ctrl_c() {
    let home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = app_with_telemetry();
    app.chat_input.input = "keep draft".to_owned();
    app.oidc_migration.open = true;
    app.oidc_migration.mode = MigrationMode::Forced;
    app.oidc_migration.generation = 4;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    // Esc returns to forced Prompt; late OidcTenantSelectionRequired enters SelectTenant instead of auto-submitting.
    oidc_migration::handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));
    assert!(app.oidc_migration.retry_message.is_some());
    assert!(!home.path().join("cache.toml").exists());
    let _ = rx.try_recv().expect("cancelled telemetry");

    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 4,
            event: SignInEvent::OidcTenantSelectionRequired {
                attempt_id: "att-4".into(),
                tenants: vec![tenant("a", "Alpha"), tenant("b", "Beta")],
                current: None,
                suggested: None,
                storage_notice: None,
            },
        },
    );
    assert!(app.oidc_migration.is_forced_open() && app.oidc_migration.retry_message.is_none());
    assert!(matches!(app.oidc_migration.phase, Phase::SelectTenant(_)));

    // Typing and pasting filter the picker instead of dismissing or reaching composer.
    event_loop::route_key(&mut app, &client, key(KeyCode::Char('b')));
    event_loop::route_paste(&mut app, &client, "et".into());
    assert_eq!(app.chat_input.input, "keep draft");
    assert!(app.oidc_migration.is_forced_open());

    // Esc clears filter first; a second Esc with no event channel keeps forced overlay open with error.
    event_loop::route_key(&mut app, &client, key(KeyCode::Esc));
    event_loop::route_key(&mut app, &client, key(KeyCode::Esc));
    assert!(app.oidc_migration.is_forced_open());
    let Phase::SelectTenant(view) = &app.oidc_migration.phase else {
        panic!("expected Phase::SelectTenant");
    };
    assert!(!view.submitting && view.picker.error.is_some());

    // 1st AccountMismatch rollback in forced mode stays on API key and returns to Prompt with retry guidance.
    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 4,
            event: SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::ApiKey),
                stored_api_key_removal: Some(StoredApiKeyRemoval::AccountMismatch),
                shell_api_key_preserved: false,
                storage_notice: None,
            },
        },
    );
    assert!(
        app.oidc_migration.is_forced_open() && matches!(app.oidc_migration.phase, Phase::Prompt)
    );
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(!home.path().join("cache.toml").exists());
    let rb = rx.try_recv().expect("rolled_back telemetry");
    assert_eq!(rb.properties.get("outcome"), Some(&json!("rolled_back")));
    assert_eq!(rb.properties.get("mode"), Some(&json!("forced")));

    // Ctrl+C during forced Phase::SelectTenant exits cleanly and records abandoned_tenant_selection once.
    app.oidc_migration.phase = Phase::SelectTenant(Default::default());
    let exit = event_loop::route_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL),
    );
    assert!(exit);
    let ev = rx.try_recv().expect("abandoned_tenant_selection outcome");
    assert_eq!(
        ev.properties.get("outcome"),
        Some(&json!("abandoned_tenant_selection"))
    );
    assert_eq!(
        ev.properties.get("api_key_removal"),
        Some(&json!("skipped"))
    );
    assert_eq!(ev.properties.get("mode"), Some(&json!("forced")));
    oidc_migration::cancel_for_exit(&mut app, &client);
    assert!(rx.try_recv().is_err());
    assert!(!home.path().join("cache.toml").exists());
}
