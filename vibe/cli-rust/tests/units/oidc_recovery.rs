//! Pure logic tests for interactive 401 -> OIDC sign-in recovery state, gates, and events.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use vibe_rs::app::{App, Severity};
use vibe_rs::focus::Focus;
use vibe_rs::headless::turn_error_outcome;
use vibe_rs::oidc_recovery::{self, Event, Phase, RecoveryReason, SignInView};
use vibe_rs::run_export::RunOutcome;
use vibe_rs::server::{CliAuthMechanism, Client, PublicTurn};
use vibe_rs::setup::auth::sign_in_flow::{SignInEvent, SignInStatus};

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

#[test]
fn parses_turn_oidc_recovery_field_and_ignores_unknown_values() {
    let stored = PublicTurn::read(&json!({
        "turn": {
            "id": "t1",
            "status": "failed",
            "error": {
                "code": "invalid_api_key",
                "message": "Invalid API key",
                "oidcRecovery": "stored_api_key"
            }
        }
    }));
    assert_eq!(
        oidc_recovery::recovery_reason_from_turn(&stored),
        Some(RecoveryReason::StoredApiKey)
    );

    let expired = PublicTurn::read(&json!({
        "turn": {
            "id": "t2",
            "status": "failed",
            "error": {
                "code": "sign_in_expired",
                "message": "Your Mistral sign-in has expired.",
                "oidcRecovery": "expired_sign_in"
            }
        }
    }));
    assert_eq!(
        oidc_recovery::recovery_reason_from_turn(&expired),
        Some(RecoveryReason::ExpiredSignIn)
    );

    // ADR 0014: absent or unknown values are ignored without failing deserialization.
    let absent = PublicTurn::read(&json!({
        "turn": {
            "id": "t3",
            "status": "failed",
            "error": { "code": "invalid_api_key", "message": "Invalid API key" }
        }
    }));
    assert_eq!(oidc_recovery::recovery_reason_from_turn(&absent), None);

    let future = PublicTurn::read(&json!({
        "turn": {
            "id": "t4",
            "status": "failed",
            "error": {
                "code": "invalid_api_key",
                "message": "Invalid API key",
                "oidcRecovery": "some_future_reason"
            }
        }
    }));
    assert_eq!(oidc_recovery::recovery_reason_from_turn(&future), None);

    // Non-failed turns never open recovery.
    let completed = PublicTurn::read(&json!({
        "turn": {
            "id": "t5",
            "status": "completed",
            "error": { "code": "invalid_api_key", "oidcRecovery": "stored_api_key" }
        }
    }));
    assert_eq!(oidc_recovery::recovery_reason_from_turn(&completed), None);
}

#[test]
fn parses_account_oidc_recovery_field_only_when_unauthorized() {
    assert_eq!(
        oidc_recovery::recovery_reason_from_account(&json!({
            "status": "unauthorized",
            "oidcRecovery": "stored_api_key"
        })),
        Some(RecoveryReason::StoredApiKey)
    );
    assert_eq!(
        oidc_recovery::recovery_reason_from_account(&json!({
            "status": "unauthorized",
            "oidcRecovery": "expired_sign_in"
        })),
        Some(RecoveryReason::ExpiredSignIn)
    );
    assert_eq!(
        oidc_recovery::recovery_reason_from_account(&json!({
            "status": "ready",
            "oidcRecovery": "stored_api_key"
        })),
        None
    );
    assert_eq!(
        oidc_recovery::recovery_reason_from_account(&json!({
            "status": "unauthorized"
        })),
        None
    );
}

#[test]
fn should_open_requires_tty_closed_and_composer_focus() {
    let mut app = App::default();
    assert!(oidc_recovery::should_open(&app, true));
    assert!(!oidc_recovery::should_open(&app, false));

    app.oidc_migration.open = true;
    assert_eq!(app.focus(), Focus::OidcMigration);
    assert!(!oidc_recovery::should_open(&app, true));
    app.oidc_migration.open = false;

    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    assert_eq!(app.focus(), Focus::OidcRecovery);
    assert!(!oidc_recovery::should_open(&app, true));
}

#[test]
fn input_guard_absorbs_immediate_keys_and_esc_dismisses_after_guard() {
    let mut app = App::default();
    let client = Arc::new(Client::stub());
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    assert!(oidc_recovery::input_guarded(&app));
    let opened = app.oidc_recovery.opened_at.expect("opened_at set");
    assert!(oidc_recovery::is_input_guarded_at(Some(opened), opened));
    assert!(!oidc_recovery::is_input_guarded_at(
        Some(opened),
        opened + oidc_recovery::INPUT_GUARD,
    ));

    // Immediate Esc and Enter during INPUT_GUARD are absorbed.
    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Esc));
    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Enter));
    oidc_recovery::select(&mut app, &client);
    assert!(app.oidc_recovery.open);
    assert!(matches!(app.oidc_recovery.phase, Phase::Prompt));

    // Once past the guard, Esc dismisses cleanly without touching transcript.
    app.oidc_recovery.opened_at = None;
    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(!app.oidc_recovery.open);
    assert_eq!(app.focus(), Focus::Composer);
    assert_eq!(app.view.transcript.revision(), 0);
}

#[test]
fn esc_while_signing_in_closes_with_warning() {
    let mut app = App::default();
    let client = Arc::new(Client::stub());
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::ExpiredSignIn);
    app.oidc_recovery.phase = Phase::SigningIn(SignInView {
        status: "Waiting for browser sign-in...".to_owned(),
        ..Default::default()
    });

    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Esc));

    assert!(!app.oidc_recovery.open);
    assert!(app.view.transcript.revision() > 0);
}

#[test]
fn completed_event_rebinds_client_to_oidc_and_closes_prompt() {
    let mut app = App::default();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    app.oidc_recovery.offered_from_account = true;
    app.oidc_recovery.generation = 2;
    app.oidc_recovery.phase = Phase::SigningIn(SignInView::default());

    // Stale generation is ignored.
    oidc_recovery::apply_event(
        &mut app,
        &client,
        Event {
            generation: 1,
            event: SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                stored_api_key_removal: None,
                shell_api_key_preserved: false,
                storage_notice: None,
            },
        },
    );
    assert!(app.oidc_recovery.open);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));

    // Current generation rebinds and closes.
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
    assert!(!app.oidc_recovery.open);
    assert!(!app.oidc_recovery.offered_from_account);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));
    assert_eq!(
        app.overlays.notice.as_ref().map(|n| n.severity),
        Some(Severity::Information)
    );
}

#[test]
fn failed_event_closes_prompt_with_warning_and_keeps_api_key_mechanism() {
    let mut app = App::default();
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    app.oidc_recovery.generation = 3;
    app.oidc_recovery.phase = Phase::SigningIn(SignInView::default());

    oidc_recovery::apply_event(
        &mut app,
        &client,
        Event {
            generation: 3,
            event: SignInEvent::Started {
                sign_in_url: "https://auth.mistral.ai/authorize".to_owned(),
            },
        },
    );
    oidc_recovery::apply_event(
        &mut app,
        &client,
        Event {
            generation: 3,
            event: SignInEvent::StatusChanged(SignInStatus::Exchanging),
        },
    );
    oidc_recovery::apply_event(
        &mut app,
        &client,
        Event {
            generation: 3,
            event: SignInEvent::Failed {
                message: "access denied".to_owned(),
                error_type: Some("oidc_error".to_owned()),
                error_reason: Some("access_denied".to_owned()),
            },
        },
    );

    assert!(!app.oidc_recovery.open);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(app.view.transcript.revision() > 0);

    // Stale Failed event from a cancelled prior attempt must not close a freshly reopened Prompt.
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    oidc_recovery::apply_event(
        &mut app,
        &client,
        Event {
            generation: 3,
            event: SignInEvent::Failed {
                message: "cancelled".to_owned(),
                error_type: None,
                error_reason: None,
            },
        },
    );
    assert!(app.oidc_recovery.open);
    assert!(matches!(app.oidc_recovery.phase, Phase::Prompt));
}

#[test]
fn headless_maps_sign_in_expired_to_config_error() {
    assert_eq!(
        turn_error_outcome(Some("sign_in_expired")),
        RunOutcome::ConfigError
    );
}
