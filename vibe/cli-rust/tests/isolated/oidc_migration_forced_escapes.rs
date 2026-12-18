//! Isolated VIBE_HOME tests for forced AccountMismatch escape, tenant-selection outage bypass, and SelectTenant Ctrl+C.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::event_loop;
use vibe_rs::oidc_migration::{self, Event, MigrationMode, Phase, SignInView};
use vibe_rs::server::{CliAuthMechanism, Client};
use vibe_rs::setup::auth::oidc::OidcTenantOption;
use vibe_rs::setup::auth::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use vibe_rs::telemetry::{self, TelemetryEvent};

fn isolated_home() -> tempfile::TempDir {
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    home
}

fn forced_app_with_post_ready() -> (App, mpsc::Receiver<TelemetryEvent>) {
    let mut app = App::default();
    let (tx, rx) = mpsc::channel(16);
    let (cmd_tx, _cmd_rx) = mpsc::channel(8);
    app.telemetry_tx = Some(tx);
    app.command_tx = Some(cmd_tx);
    app.session.session_id = Some("sess-1".into());
    app.oidc_migration.open = true;
    app.oidc_migration.offered_this_session = true;
    app.oidc_migration.mode = MigrationMode::Forced;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration.opened_at = None;
    (app, rx)
}

fn mismatch_event(generation: u64) -> Event {
    Event {
        generation,
        event: SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(CliAuthMechanism::ApiKey),
            stored_api_key_removal: Some(StoredApiKeyRemoval::AccountMismatch),
            shell_api_key_preserved: false,
            storage_notice: None,
        },
    }
}

fn tenant(id: &str, name: &str) -> OidcTenantOption {
    OidcTenantOption {
        organization_id: format!("org-{id}"),
        organization_name: name.into(),
        workspace_id: format!("ws-{id}"),
        workspace_name: "Default".into(),
    }
}

fn tenant_failed(generation: u64, message: &str) -> Event {
    Event {
        generation,
        event: SignInEvent::OidcTenantSelectionFailed {
            message: message.into(),
        },
    }
}

fn recv_outcome(
    rx: &mut mpsc::Receiver<TelemetryEvent>,
    outcome: &str,
    mode: &str,
) -> TelemetryEvent {
    let ev = rx
        .try_recv()
        .expect("expected OIDC migration outcome telemetry");
    assert_eq!(ev.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(ev.properties.get("outcome"), Some(&json!(outcome)));
    assert_eq!(ev.properties.get("mode"), Some(&json!(mode)));
    ev
}

#[tokio::test]
async fn forced_mode_account_mismatch_retries_once_then_continues_on_api_key_without_cooldown() {
    let home = isolated_home();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = forced_app_with_post_ready();
    app.oidc_migration.generation = 1;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    // 1st mismatch resets any prior outage streak and returns to forced prompt with guidance and no cooldown.
    app.oidc_migration.consecutive_unavailable_failures = 1;
    oidc_migration::apply_event(&mut app, &client, mismatch_event(1));
    assert!(app.oidc_migration.is_forced_open());
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));
    assert_eq!(app.oidc_migration.consecutive_account_mismatches, 1);
    assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 0);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(!home.path().join("cache.toml").exists());
    assert!(!app.whoami.has_asked());
    let retry_msg = app
        .oidc_migration
        .retry_message
        .as_deref()
        .expect("retry guidance on 1st mismatch");
    assert!(retry_msg.contains("different organization"));
    assert!(retry_msg.contains("matching your API key"));

    let first = recv_outcome(&mut rx, "rolled_back", "forced");
    assert_eq!(
        first.properties.get("api_key_removal"),
        Some(&json!("account_mismatch"))
    );

    // 2nd consecutive mismatch closes forced prompt, keeps API key with NO cooldown, and refreshes post_ready.
    let gen = app.oidc_migration.generation;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
    oidc_migration::apply_event(&mut app, &client, mismatch_event(gen));
    assert!(!app.oidc_migration.open);
    assert_eq!(app.oidc_migration.consecutive_account_mismatches, 0);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(!home.path().join("cache.toml").exists());
    assert!(app.view.transcript.revision() > 0);
    assert!(app.whoami.has_asked());

    let second = recv_outcome(&mut rx, "rolled_back", "forced");
    assert_eq!(
        second.properties.get("api_key_removal"),
        Some(&json!("account_mismatch"))
    );
    assert!(rx.try_recv().is_err());
}

#[tokio::test]
async fn forced_mode_two_consecutive_tenant_selection_failures_bypass_without_cooldown() {
    let home = isolated_home();
    let (client, mut frames) = Client::stub_answering();
    let client = Arc::new(client);
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut rx) = forced_app_with_post_ready();
    app.oidc_migration.generation = 3;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    // Simulate one prior sign-in outage; entering SelectTenant must reset the outage streak.
    app.oidc_migration.consecutive_unavailable_failures = 1;

    // Out-of-phase OidcTenantSelectionFailed while not in SelectTenant is ignored.
    oidc_migration::apply_event(&mut app, &client, tenant_failed(3, "stale"));
    assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 1);

    // Enter Phase::SelectTenant: successful sign-in resets consecutive_unavailable_failures to 0.
    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 3,
            event: SignInEvent::OidcTenantSelectionRequired {
                attempt_id: "att-3".into(),
                tenants: vec![tenant("a", "Alpha"), tenant("b", "Beta")],
                current: None,
                suggested: None,
                storage_notice: None,
            },
        },
    );
    assert!(matches!(app.oidc_migration.phase, Phase::SelectTenant(_)));
    assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 0);

    // 1st tenant selection error stays in picker with inline error and increments outage counter to 1.
    oidc_migration::apply_event(
        &mut app,
        &client,
        tenant_failed(
            3,
            "This app-server does not support organization selection.",
        ),
    );
    assert!(app.oidc_migration.is_forced_open());
    assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 1);
    assert!(!home.path().join("cache.toml").exists());
    assert!(!app.whoami.has_asked());
    assert!(rx.try_recv().is_err());
    let Phase::SelectTenant(view) = &app.oidc_migration.phase else {
        panic!("expected Phase::SelectTenant after 1st failure");
    };
    assert!(!view.submitting && view.picker.error.is_some());

    // 2nd consecutive tenant selection error bypasses without cooldown, reconciles via setup/oidc-cancel, and refreshes post_ready.
    oidc_migration::apply_event(&mut app, &client, tenant_failed(3, "backend 503"));
    assert!(!app.oidc_migration.open);
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));
    assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 0);
    assert!(!home.path().join("cache.toml").exists());
    assert!(app.view.transcript.revision() > 0);
    assert!(app.whoami.has_asked());

    let cancel_frame = tokio::time::timeout(std::time::Duration::from_secs(2), frames.recv())
        .await
        .expect("setup/oidc-cancel sent on wire")
        .expect("wire frame");
    assert_eq!(
        cancel_frame.get("method"),
        Some(&json!("setup/oidc-cancel"))
    );
    assert_eq!(
        cancel_frame.pointer("/params/attemptId"),
        Some(&json!("att-3"))
    );
    // Mechanism-less setup/oidc-cancel reply must not assume OIDC; post_ready still runs.
    let _ = tokio::time::timeout(std::time::Duration::from_secs(2), frames.recv()).await;
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));

    let bypass = recv_outcome(&mut rx, "bypassed_unavailable", "forced");
    assert_eq!(
        bypass.properties.get("error_type"),
        Some(&json!("client_error"))
    );
    assert_eq!(
        bypass.properties.get("error_reason"),
        Some(&json!("tenant_selection_failed"))
    );
    assert!(rx.try_recv().is_err());
}

#[test]
fn ctrl_c_in_select_tenant_records_abandoned_tenant_selection_without_cooldown() {
    let home = isolated_home();
    let client = Arc::new(Client::stub());

    for (mode, wire) in [
        (MigrationMode::Forced, "forced"),
        (MigrationMode::Soft, "soft"),
    ] {
        let mut app = App::default();
        let (tx, mut rx) = mpsc::channel(8);
        app.telemetry_tx = Some(tx);
        app.oidc_migration.open = true;
        app.oidc_migration.mode = mode;
        app.oidc_migration.phase = Phase::SelectTenant(Default::default());

        if mode.is_forced() {
            let exit = event_loop::route_key(
                &mut app,
                &client,
                KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL),
            );
            assert!(exit);
        } else {
            oidc_migration::cancel_for_exit(&mut app, &client);
        }

        let event = recv_outcome(&mut rx, "abandoned_tenant_selection", wire);
        assert_eq!(
            event.properties.get("api_key_removal"),
            Some(&json!("skipped"))
        );

        // Idempotent on teardown call and writes no cooldown.
        oidc_migration::cancel_for_exit(&mut app, &client);
        assert!(rx.try_recv().is_err());
        assert!(!home.path().join("cache.toml").exists());
    }
}

#[tokio::test]
async fn exit_cancel_in_signing_in_awaits_server_cancel_before_shutdown() {
    let _home = isolated_home();
    let (c, mut frames) =
        Client::stub_with_responder(|f| match f.get("method").and_then(|v| v.as_str()) {
            Some("setup/oidc-start") => {
                Some(Ok(json!({ "attemptId": "att-si", "flow": "browser" })))
            }
            Some("setup/oidc-poll") => Some(Ok(json!({ "status": "waiting" }))),
            Some("setup/oidc-cancel") => Some(Ok(json!({}))),
            _ => Some(Ok(serde_json::Value::Null)),
        });
    let client = Arc::new(c);
    let (mut app, mut rx) = forced_app_with_post_ready();
    let (ui_tx, _ui_rx) = mpsc::channel(16);
    app.events = Some(ui_tx);
    oidc_migration::choose(&mut app, &client, 0);
    while frames.recv().await.unwrap()["method"] != "setup/oidc-poll" {}
    oidc_migration::cancel_for_exit(&mut app, &client);
    oidc_migration::await_exit_cancel(&mut app, &client, std::time::Duration::from_secs(2)).await;
    let cancel = frames
        .try_recv()
        .expect("setup/oidc-cancel delivered before await_exit returned");
    assert_eq!(cancel["method"], "setup/oidc-cancel");
    assert_eq!(cancel["params"]["attemptId"], "att-si");
    assert_eq!(
        rx.try_recv().unwrap().properties.get("action"),
        Some(&json!("accept"))
    );
    assert_eq!(
        rx.try_recv().unwrap().properties.get("outcome"),
        Some(&json!("cancelled"))
    );
}
