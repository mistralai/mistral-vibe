//! Isolated tests for reconciled forced tenant-selection bypass and bounded SelectTenant exit cancel.

use std::sync::Arc;
use std::time::Duration;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::event_loop;
use vibe_rs::oidc_migration::{self, Event, MigrationMode, Phase, SelectTenantView};
use vibe_rs::server::{CliAuthMechanism, Client, RequestFailure};
use vibe_rs::setup::auth::sign_in_flow::SignInEvent;
use vibe_rs::telemetry::{self, TelemetryEvent};
use vibe_rs::ui_event::{self, UiEvent};

fn isolated_home() -> tempfile::TempDir {
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    home
}

fn forced_picker_app(
    attempt_id: &str,
) -> (App, mpsc::Receiver<TelemetryEvent>, mpsc::Receiver<UiEvent>) {
    let mut app = App::default();
    let (tel_tx, tel_rx) = mpsc::channel(16);
    let (cmd_tx, _cmd_rx) = mpsc::channel(8);
    let (ui_tx, ui_rx) = mpsc::channel(16);
    app.telemetry_tx = Some(tel_tx);
    app.command_tx = Some(cmd_tx);
    app.events = Some(ui_tx);
    app.session.session_id = Some("sess-1".into());
    app.oidc_migration.open = true;
    app.oidc_migration.offered_this_session = true;
    app.oidc_migration.mode = MigrationMode::Forced;
    app.oidc_migration.generation = 7;
    app.oidc_migration.phase = Phase::SelectTenant(Box::new(SelectTenantView {
        attempt_id: attempt_id.to_owned(),
        ..Default::default()
    }));
    (app, tel_rx, ui_rx)
}

fn fail_twice(app: &mut App, client: &Arc<Client>, msg: &str) {
    for _ in 0..2 {
        oidc_migration::apply_event(
            app,
            client,
            Event {
                generation: 7,
                event: SignInEvent::OidcTenantSelectionFailed {
                    message: msg.to_owned(),
                },
            },
        );
    }
}

fn last_transcript(app: &App) -> String {
    let id = app
        .view
        .transcript
        .entry(app.view.transcript.entry_count() - 1)
        .expect("entry")
        .id
        .to_owned();
    app.view.transcript.entry_raw(&id).expect("raw").to_string()
}

fn cancel_client(
    reply: Result<Value, RequestFailure>,
) -> (Arc<Client>, mpsc::UnboundedReceiver<Value>) {
    let (c, rx) = Client::stub_with_responder(move |f| {
        if f.get("method") == Some(&json!("setup/oidc-cancel")) {
            return Some(match &reply {
                Ok(v) => Ok(v.clone()),
                Err(_) => Err(RequestFailure::AppServerClosed),
            });
        }
        Some(Ok(Value::Null))
    });
    (Arc::new(c), rx)
}

fn assert_cancel(frame: &Value, id: &str) {
    assert_eq!(frame.get("method"), Some(&json!("setup/oidc-cancel")));
    assert_eq!(frame.pointer("/params/attemptId"), Some(&json!(id)));
}

fn assert_outcome(rx: &mut mpsc::Receiver<TelemetryEvent>, outcome: &str, removal: &str) {
    let ev = rx.try_recv().expect("outcome telemetry");
    assert_eq!(ev.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(ev.properties.get("outcome"), Some(&json!(outcome)));
    assert_eq!(ev.properties.get("api_key_removal"), Some(&json!(removal)));
    assert_eq!(ev.properties.get("mode"), Some(&json!("forced")));
    assert!(rx.try_recv().is_err());
}

#[tokio::test]
async fn forced_bypass_reconcile_completed_on_oidc_emits_completed_once_with_copy() {
    let _home = isolated_home();
    let (client, mut frames) = cancel_client(Ok(json!({
        "cliAuthMechanism": "oidc",
        "storedApiKeyRemoval": "removed",
        "shellApiKeyPreserved": false
    })));
    let (mut app, mut tel_rx, mut ui_rx) = forced_picker_app("att-match");

    fail_twice(&mut app, &client, "backend 503");
    assert!(!app.oidc_migration.open);
    assert!(tel_rx.try_recv().is_err());
    assert_eq!(app.view.transcript.entry_count(), 0);
    assert_cancel(&frames.recv().await.unwrap(), "att-match");

    let ev = tokio::time::timeout(Duration::from_secs(2), ui_rx.recv())
        .await
        .unwrap()
        .unwrap();
    assert!(matches!(ev, UiEvent::OidcMigrationReconciled(_)));
    ui_event::apply(&mut app, &client, ev);

    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));
    let tel = tel_rx.try_recv().expect("completed telemetry");
    assert_eq!(tel.properties.get("outcome"), Some(&json!("completed")));
    assert_eq!(
        tel.properties.get("api_key_removal"),
        Some(&json!("removed"))
    );
    assert_eq!(tel.properties.get("mode"), Some(&json!("forced")));
    assert!(!tel.properties.contains_key("error_type") && tel_rx.try_recv().is_err());

    let text = last_transcript(&app);
    assert!(
        text.contains("default organization")
            && text.contains("Switched to Mistral account sign-in (OIDC)"),
        "{text}"
    );
    assert!(!text.contains("prompted again next session"), "{text}");
}

#[tokio::test]
async fn forced_bypass_reconcile_rolled_back_on_mismatch_emits_rolled_back_once_with_copy() {
    let _home = isolated_home();
    let (client, mut frames) = cancel_client(Ok(json!({
        "cliAuthMechanism": "api_key",
        "storedApiKeyRemoval": "account_mismatch",
        "shellApiKeyPreserved": false
    })));
    let (mut app, mut tel_rx, mut ui_rx) = forced_picker_app("att-mismatch");

    fail_twice(&mut app, &client, "backend 503");
    assert!(tel_rx.try_recv().is_err());
    assert_cancel(&frames.recv().await.unwrap(), "att-mismatch");
    ui_event::apply(&mut app, &client, ui_rx.recv().await.unwrap());

    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    let tel = tel_rx.try_recv().expect("rolled_back telemetry");
    assert_eq!(tel.properties.get("outcome"), Some(&json!("rolled_back")));
    assert_eq!(
        tel.properties.get("api_key_removal"),
        Some(&json!("account_mismatch"))
    );
    assert_eq!(tel.properties.get("mode"), Some(&json!("forced")));
    assert!(!tel.properties.contains_key("error_type") && tel_rx.try_recv().is_err());

    let text = last_transcript(&app);
    assert!(
        text.contains("rolled back to your existing API key"),
        "{text}"
    );
    assert!(text.contains("prompted again next session"), "{text}");
}

#[tokio::test(start_paused = true)]
async fn forced_bypass_reconcile_rpc_error_timeout_and_missing_attempt_emit_once() {
    let _home = isolated_home();

    // RPC error path: does not assume OIDC.
    let (err_client, _) = cancel_client(Err(RequestFailure::AppServerClosed));
    err_client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app, mut tel_rx, mut ui_rx) = forced_picker_app("att-err");
    fail_twice(&mut app, &err_client, "backend 503");
    assert!(tel_rx.try_recv().is_err());
    ui_event::apply(&mut app, &err_client, ui_rx.recv().await.unwrap());
    assert_eq!(
        err_client.cli_auth_mechanism(),
        Some(CliAuthMechanism::ApiKey)
    );
    let tel = tel_rx.try_recv().expect("error telemetry");
    assert_eq!(
        tel.properties.get("outcome"),
        Some(&json!("bypassed_unavailable"))
    );
    assert_eq!(
        tel.properties.get("error_type"),
        Some(&json!("client_error"))
    );
    assert_eq!(
        tel.properties.get("error_reason"),
        Some(&json!("tenant_selection_failed"))
    );
    assert_eq!(tel.properties.get("mode"), Some(&json!("forced")));
    assert!(tel_rx.try_recv().is_err());
    let text = last_transcript(&app);
    assert!(text.contains("could not be confirmed"), "{text}");
    assert!(!text.contains("prompted again next session"), "{text}");

    // Timeout path (silent server): does not assume OIDC.
    let (silent, mut sframes) = Client::stub_silent();
    let silent = Arc::new(silent);
    silent.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let (mut app2, mut tel2, mut ui2) = forced_picker_app("att-to");
    fail_twice(&mut app2, &silent, "backend 504");
    assert!(tel2.try_recv().is_err());
    assert_cancel(&sframes.recv().await.unwrap(), "att-to");
    ui_event::apply(&mut app2, &silent, ui2.recv().await.unwrap());
    assert_eq!(silent.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert_eq!(
        tel2.try_recv().unwrap().properties.get("outcome"),
        Some(&json!("bypassed_unavailable"))
    );
    assert!(tel2.try_recv().is_err());

    // Stale reconcile event (generation mismatch or prompt reopened) is ignored.
    let (stale_client, _) = cancel_client(Ok(json!({
        "cliAuthMechanism": "oidc",
        "storedApiKeyRemoval": "removed"
    })));
    let (mut app_s, mut tel_s, mut ui_s) = forced_picker_app("att-stale");
    fail_twice(&mut app_s, &stale_client, "backend 503");
    let stale_ev = ui_s.recv().await.unwrap();
    app_s.oidc_migration.generation = app_s.oidc_migration.generation.wrapping_add(1);
    ui_event::apply(&mut app_s, &stale_client, stale_ev);
    assert!(tel_s.try_recv().is_err() && app_s.view.transcript.entry_count() == 0);

    // Missing attempt_id path (synchronous neutral fallback, no double emit).
    let (mut app3, mut tel3, mut ui3) = forced_picker_app("");
    fail_twice(&mut app3, &err_client, "backend 500");
    assert_eq!(
        tel3.try_recv().unwrap().properties.get("outcome"),
        Some(&json!("bypassed_unavailable"))
    );
    assert!(tel3.try_recv().is_err() && ui3.try_recv().is_err());
    assert!(last_transcript(&app3).contains("could not be confirmed"));
}

#[tokio::test]
async fn ctrl_c_in_select_tenant_sends_bounded_cancel_and_reconciles_exit() {
    let _home = isolated_home();
    let ctrl_c = KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL);

    // Match: OIDC kept, legacy key removed, idempotent on second teardown call.
    let (c_ok, mut f_ok) = cancel_client(Ok(json!({
        "cliAuthMechanism": "oidc",
        "storedApiKeyRemoval": "removed"
    })));
    let (mut app, mut tel, _) = forced_picker_app("att-exit-ok");
    assert!(event_loop::route_key(&mut app, &c_ok, ctrl_c) && app.oidc_migration.exit_recorded);
    assert_cancel(&f_ok.recv().await.unwrap(), "att-exit-ok");
    oidc_migration::await_exit_cancel(&mut app, &c_ok, Duration::from_secs(2)).await;
    assert_eq!(c_ok.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));
    assert_outcome(&mut tel, "abandoned_tenant_selection", "removed");
    oidc_migration::cancel_for_exit(&mut app, &c_ok);
    oidc_migration::await_exit_cancel(&mut app, &c_ok, Duration::from_secs(1)).await;
    assert!(tel.try_recv().is_err());

    // Mismatch: rolled back to API key on exit.
    let (c_mm, mut f_mm) = cancel_client(Ok(json!({
        "cliAuthMechanism": "api_key",
        "storedApiKeyRemoval": "account_mismatch"
    })));
    let (mut app_mm, mut tel_mm, _) = forced_picker_app("att-exit-mm");
    assert!(event_loop::route_key(&mut app_mm, &c_mm, ctrl_c));
    assert_cancel(&f_mm.recv().await.unwrap(), "att-exit-mm");
    oidc_migration::await_exit_cancel(&mut app_mm, &c_mm, Duration::from_secs(2)).await;
    assert_eq!(c_mm.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert_outcome(
        &mut tel_mm,
        "abandoned_tenant_selection",
        "account_mismatch",
    );

    // Silent server: bounded wait times out cleanly and emits skipped once.
    let (c_to, mut f_to) = Client::stub_silent();
    let c_to = Arc::new(c_to);
    let (mut app_to, mut tel_to, _) = forced_picker_app("att-exit-to");
    assert!(event_loop::route_key(&mut app_to, &c_to, ctrl_c));
    assert_cancel(&f_to.recv().await.unwrap(), "att-exit-to");
    oidc_migration::await_exit_cancel(&mut app_to, &c_to, Duration::from_millis(50)).await;
    assert_outcome(&mut tel_to, "abandoned_tenant_selection", "skipped");

    // Unreachable server: falls back immediately without hanging.
    let c_dead = Arc::new(Client::stub());
    let (mut app_d, mut tel_d, _) = forced_picker_app("att-exit-dead");
    assert!(event_loop::route_key(&mut app_d, &c_dead, ctrl_c));
    assert_outcome(&mut tel_d, "abandoned_tenant_selection", "skipped");
}
