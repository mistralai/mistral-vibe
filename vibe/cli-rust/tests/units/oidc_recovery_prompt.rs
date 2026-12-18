//! Tests for 401 recovery options, typing/paste dismissal, telemetry, and mutation guards.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::event_handler;
use vibe_rs::event_loop;
use vibe_rs::focus::Focus;
use vibe_rs::oidc_recovery::{self, Event, Phase, RecoveryReason, SignInView};
use vibe_rs::provider_key;
use vibe_rs::server::{CliAuthMechanism, Client, PublicTurn};
use vibe_rs::setup::auth::sign_in_flow::SignInEvent;
use vibe_rs::telemetry::{self, TelemetryEvent};

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

fn watch_telemetry(app: &mut App) -> mpsc::Receiver<TelemetryEvent> {
    let (tx, rx) = mpsc::channel(32);
    app.telemetry_tx = Some(tx);
    rx
}

fn drain_recovery_events(rx: &mut mpsc::Receiver<TelemetryEvent>) -> Vec<(&'static str, Value)> {
    std::iter::from_fn(|| rx.try_recv().ok())
        .filter(|e| e.name.starts_with("vibe.oidc_recovery."))
        .map(|e| (e.name, json!(e.properties)))
        .collect()
}

fn app_with_missing_key_model() -> App {
    let mut app = App::default();
    let runtime = json!({
        "runtime": {
            "config": {
                "activeModel": {"alias": "custom-m", "thinking": "off"},
                "defaultModelAlias": "custom-m",
                "models": [
                    {
                        "alias": "custom-m",
                        "displayName": "Custom M",
                        "thinking": "off",
                        "thinkingLevels": ["off"],
                        "missingApiKey": {"provider": "custom-p", "envVar": "CUSTOM_API_KEY"}
                    }
                ]
            }
        }
    });
    event_handler::apply_runtime_value(&mut app, &runtime);
    app
}

#[test]
fn should_open_requires_empty_composer() {
    let mut app = App::default();
    assert!(oidc_recovery::should_open(&app, true));
    app.chat_input.input = "draft text".into();
    assert!(!oidc_recovery::should_open(&app, true));
}

#[test]
fn typing_and_paste_dismiss_prompt_and_reach_composer() {
    let mut app = App::default();
    let mut rx = watch_telemetry(&mut app);
    let client = Arc::new(Client::stub());
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    assert_eq!(app.focus(), Focus::OidcRecovery);

    // Printable typing dismisses immediately (even inside INPUT_GUARD) and reaches composer.
    event_loop::route_key(&mut app, &client, key(KeyCode::Char('h')));
    assert!(!app.oidc_recovery.open);
    assert_eq!(app.focus(), Focus::Composer);
    assert_eq!(app.chat_input.input, "h");

    let events = drain_recovery_events(&mut rx);
    assert_eq!(events.len(), 2);
    assert_eq!(events[0].0, telemetry::event::OIDC_RECOVERY_PROMPT_SHOWN);
    assert_eq!(events[0].1["reason"], "stored_api_key");
    assert_eq!(events[1].0, telemetry::event::OIDC_RECOVERY_OUTCOME);
    assert_eq!(events[1].1["outcome"], "dismissed");

    // Paste also dismisses in Prompt phase and lands in composer, but not during SigningIn.
    app.chat_input.input.clear();
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::ExpiredSignIn);
    assert!(oidc_recovery::dismiss_for_paste(&mut app));
    assert!(!app.oidc_recovery.open);

    oidc_recovery::open_with_reason(&mut app, RecoveryReason::ExpiredSignIn);
    app.oidc_recovery.phase = Phase::SigningIn(SignInView::default());
    assert!(!oidc_recovery::dismiss_for_typing(
        &mut app,
        &key(KeyCode::Char('x'))
    ));
    assert!(!oidc_recovery::dismiss_for_paste(&mut app));
    assert!(app.oidc_recovery.open);
}

#[test]
fn stored_api_key_option_one_opens_mistral_prompt_and_records_outcome() {
    let client = Arc::new(Client::stub());
    // Even if active model is a non-Mistral model with missing_api_key, Option 1 targets Mistral.
    let mut app = app_with_missing_key_model();
    let mut rx = watch_telemetry(&mut app);
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    app.oidc_recovery.opened_at = None;
    assert_eq!(oidc_recovery::choice_count(RecoveryReason::StoredApiKey), 2);
    assert_eq!(app.oidc_recovery.list.selected(), 0);

    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Down));
    assert_eq!(app.oidc_recovery.list.selected(), 1);
    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Enter));

    assert!(!app.oidc_recovery.open);
    assert!(app.provider_key.open);
    assert_eq!(app.provider_key.provider, "mistral");
    let events = drain_recovery_events(&mut rx);
    assert_eq!(
        events.last().unwrap().0,
        telemetry::event::OIDC_RECOVERY_OUTCOME
    );
    assert_eq!(events.last().unwrap().1["outcome"], "entered_api_key");
    assert_eq!(events.last().unwrap().1["reason"], "stored_api_key");

    // Stale/cancelled provider_key save must NOT overwrite client auth mechanism.
    client.set_cli_auth_mechanism(CliAuthMechanism::Oidc);
    let stale_id = app.provider_key.prompt_id.clone();
    provider_key::close(&mut app);
    provider_key::apply_event(
        &mut app,
        &client,
        provider_key::Event {
            prompt_id: stale_id,
            outcome: Ok(()),
            error_type: None,
            config: None,
            cli_auth_mechanism: Some(CliAuthMechanism::ApiKey),
        },
    );
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));

    // Active provider_key save rebinds client auth mechanism atomically.
    provider_key::ask_for_mistral(&mut app);
    let active_id = app.provider_key.prompt_id.clone();
    provider_key::apply_event(
        &mut app,
        &client,
        provider_key::Event {
            prompt_id: active_id,
            outcome: Ok(()),
            error_type: None,
            config: None,
            cli_auth_mechanism: Some(CliAuthMechanism::ApiKey),
        },
    );
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));

    // ExpiredSignIn has only 1 choice (index 1 is a no-op).
    let mut expired_app = App::default();
    oidc_recovery::open_with_reason(&mut expired_app, RecoveryReason::ExpiredSignIn);
    assert_eq!(
        oidc_recovery::choice_count(RecoveryReason::ExpiredSignIn),
        1
    );
    oidc_recovery::choose(&mut expired_app, &client, 1);
    assert!(expired_app.oidc_recovery.open);
    assert!(!expired_app.provider_key.open);
}

#[test]
fn offered_from_account_once_guard_prevents_reopening_on_second_account_read() {
    let mut app = App::default();
    let account = json!({
        "status": "unauthorized",
        "oidcRecovery": "stored_api_key"
    });
    assert!(oidc_recovery::maybe_open_from_account_with_tty(
        &mut app, &account, true
    ));
    assert!(app.oidc_recovery.open);
    assert!(app.oidc_recovery.offered_from_account);

    oidc_recovery::dismiss(&mut app);
    assert!(!app.oidc_recovery.open);

    // Second account/read must NOT reopen the startup prompt once offered.
    assert!(!oidc_recovery::maybe_open_from_account_with_tty(
        &mut app, &account, true
    ));
    assert!(!app.oidc_recovery.open);
}

#[test]
fn settle_turn_end_suppresses_provider_key_when_recovery_opens_or_is_open() {
    let client = Arc::new(Client::stub());
    let recovery_turn = PublicTurn::read(&json!({
        "turn": {
            "id": "t-rec",
            "status": "failed",
            "error": {
                "code": "invalid_api_key",
                "message": "Invalid API key",
                "oidcRecovery": "stored_api_key"
            }
        }
    }));
    let plain_turn = PublicTurn::read(&json!({
        "turn": {
            "id": "t-plain",
            "status": "failed",
            "error": {
                "code": "invalid_api_key",
                "message": "Invalid API key"
            }
        }
    }));

    // Opening recovery suppresses provider_key::ask_for_active_model.
    let mut app = app_with_missing_key_model();
    event_handler::settle_turn_end_with_tty(&mut app, &client, &recovery_turn, true);
    assert!(app.oidc_recovery.open);
    assert!(!app.provider_key.open);

    // Already-open recovery also suppresses provider_key on another invalid_api_key turn.
    event_handler::settle_turn_end_with_tty(&mut app, &client, &plain_turn, true);
    assert!(app.oidc_recovery.open);
    assert!(!app.provider_key.open);

    // Without oidcRecovery, plain invalid_api_key still opens provider_key.
    let mut plain_app = app_with_missing_key_model();
    event_handler::settle_turn_end_with_tty(&mut plain_app, &client, &plain_turn, true);
    assert!(!plain_app.oidc_recovery.open);
    assert!(plain_app.provider_key.open);
}

#[test]
fn sign_in_outcomes_emit_closed_vocabulary_telemetry() {
    let client = Arc::new(Client::stub());

    // Cancelled
    let mut app = App::default();
    let mut rx = watch_telemetry(&mut app);
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    app.oidc_recovery.phase = Phase::SigningIn(SignInView::default());
    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Esc));
    let events = drain_recovery_events(&mut rx);
    assert_eq!(events[1].1["outcome"], "cancelled");
    assert_eq!(events[1].1["reason"], "stored_api_key");

    // Completed
    let mut app = App::default();
    let mut rx = watch_telemetry(&mut app);
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::ExpiredSignIn);
    app.oidc_recovery.generation = 2;
    app.oidc_recovery.phase = Phase::SigningIn(SignInView::default());
    oidc_recovery::apply_event(
        &mut app,
        &client,
        Event {
            generation: 2,
            event: SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                stored_api_key_removal: None,
                shell_api_key_preserved: false,
                storage_notice: None,
            },
        },
    );
    let events = drain_recovery_events(&mut rx);
    assert_eq!(events[1].1["outcome"], "completed");
    assert_eq!(events[1].1["reason"], "expired_sign_in");

    // Failed with error_type & error_reason
    let mut app = App::default();
    let mut rx = watch_telemetry(&mut app);
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    app.oidc_recovery.generation = 3;
    app.oidc_recovery.phase = Phase::SigningIn(SignInView::default());
    oidc_recovery::apply_event(
        &mut app,
        &client,
        Event {
            generation: 3,
            event: SignInEvent::Failed {
                message: "Browser timed out".into(),
                error_type: Some("unexpected_error".into()),
                error_reason: Some("browser_timeout".into()),
            },
        },
    );
    let events = drain_recovery_events(&mut rx);
    assert_eq!(events[1].1["outcome"], "failed");
    assert_eq!(events[1].1["error_type"], "unexpected_error");
    assert_eq!(events[1].1["error_reason"], "browser_timeout");
}
