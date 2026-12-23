//! Pure logic tests for forced OIDC migration mode, wire parsing, failure classification, rendering, and telemetry.

use std::sync::Arc;

use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::Terminal;
use serde_json::json;
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::clock;
use vibe_rs::message_queue::{Prompt, QueueItem};
use vibe_rs::oidc_migration::{self, Event, MigrationMode, Phase, SignInView};
use vibe_rs::server::{CliAuthMechanism, Client};
use vibe_rs::setup::auth::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use vibe_rs::telemetry;

use crate::common::entries::assistant;

#[test]
fn server_migration_mode_parses_soft_forced_and_legacy_fallback() {
    assert_eq!(
        oidc_migration::server_migration_mode(&json!({
            "offerOidcMigration": true,
            "oidcMigrationMode": "forced"
        })),
        Some(MigrationMode::Forced)
    );
    assert_eq!(
        oidc_migration::server_migration_mode(&json!({
            "offerOidcMigration": true,
            "oidcMigrationMode": "soft"
        })),
        Some(MigrationMode::Soft)
    );
    // Older server omitting oidcMigrationMode falls back to Soft (ADR 0014).
    assert_eq!(
        oidc_migration::server_migration_mode(&json!({
            "offerOidcMigration": true
        })),
        Some(MigrationMode::Soft)
    );
    // Unknown future mode with offerOidcMigration=true falls back safely to Soft.
    assert_eq!(
        oidc_migration::server_migration_mode(&json!({
            "offerOidcMigration": true,
            "oidcMigrationMode": "future_mode"
        })),
        Some(MigrationMode::Soft)
    );
    assert_eq!(
        oidc_migration::server_migration_mode(&json!({
            "offerOidcMigration": false,
            "oidcMigrationMode": "forced"
        })),
        None
    );
    assert_eq!(oidc_migration::server_migration_mode(&json!({})), None);
}

#[test]
fn is_unavailable_failure_classifies_outage_vs_user_errors() {
    for (error_type, error_reason) in [
        (Some("unexpected_error"), Some("network_error")),
        (Some("unexpected_error"), Some("provider_error")),
        (Some("oidc_error"), Some("oidc_error")),
        (Some("unexpected_error"), Some("browser_timeout")),
        (Some("unexpected_error"), Some("timeout")),
        (Some("unexpected_error"), Some("callback_bind_error")),
        (Some("storage_error"), Some("storage_error")),
        (Some("unexpected_error"), Some("unexpected_error")),
        (Some("client_error"), Some("unavailable")),
        (Some("client_error"), Some("rpc_error")),
        (Some("client_error"), None),
        (Some("oidc_error"), Some("future_outage_reason")),
        (None, None),
    ] {
        assert!(
            oidc_migration::is_unavailable_failure(error_type, error_reason),
            "expected unavailable for ({error_type:?}, {error_reason:?})"
        );
    }

    for (error_type, error_reason) in [
        (Some("oidc_error"), Some("access_denied")),
        (Some("access_denied"), None),
        (Some("oidc_error"), Some("cancelled")),
        (Some("cancelled"), Some("cancelled")),
        (Some("cancelled"), None),
        (Some("client_error"), Some("cancel_timeout")),
    ] {
        assert!(
            !oidc_migration::is_unavailable_failure(error_type, error_reason),
            "expected non-unavailable for ({error_type:?}, {error_reason:?})"
        );
    }
}

#[test]
fn should_offer_in_forced_mode_ignores_typing_and_resume_but_still_gates_non_tty_and_active_turn() {
    let forced_account = json!({
        "offerOidcMigration": true,
        "oidcMigrationMode": "forced"
    });

    // Non-TTY (vibe -p / piped) is never forced.
    let mut app = App::default();
    assert!(!oidc_migration::should_offer(
        &app,
        &forced_account,
        false,
        1_000
    ));

    // Non-fresh session (--resume / --continue), existing history, and non-empty composer still open forced prompt.
    app.session.fresh_for_oidc_migration = false;
    app.chat_input.input = "already typing before account/read".to_owned();
    app.view
        .transcript
        .add(&assistant("m1", "previous turn").completed().wrapped());
    assert!(oidc_migration::should_offer(
        &app,
        &forced_account,
        true,
        1_000
    ));

    // Active turn or queued prompt does not interrupt mid-turn.
    app.session.active_turn_id = Some("turn-1".into());
    assert!(!oidc_migration::should_offer(
        &app,
        &forced_account,
        true,
        1_000
    ));
    app.session.active_turn_id = None;

    app.queue.items.push(QueueItem {
        queue_item_id: None,
        message_id: "q1".into(),
        server_message_id: "q1".into(),
        prompt: Prompt::from("hi".to_owned()),
        mentions: None,
        sent: false,
        ever_sent: false,
        revision: 0,
        replacing: false,
        behind_compact: false,
    });
    assert!(!oidc_migration::should_offer(
        &app,
        &forced_account,
        true,
        1_000
    ));
}

#[test]
fn forced_prompt_rendering_shows_retiring_copy_hints_and_retry_message() {
    let render = |retry: Option<&str>| -> String {
        let mut app = App::default();
        app.oidc_migration.open = true;
        app.oidc_migration.mode = MigrationMode::Forced;
        app.oidc_migration.phase = Phase::Prompt;
        app.oidc_migration.retry_message = retry.map(str::to_owned);
        let (w, h) = (100u16, 14u16);
        let mut terminal = Terminal::new(TestBackend::new(w, h)).unwrap();
        terminal
            .draw(|f| vibe_rs::ui::oidc_migration::draw(&mut app, f, Rect::new(0, 0, w, h)))
            .unwrap();
        (0..h)
            .map(|y| {
                (0..w)
                    .map(|x| terminal.backend().buffer()[(x, y)].symbol())
                    .collect::<String>()
            })
            .collect::<Vec<_>>()
            .join("\n")
    };

    let initial = render(None);
    assert!(
        initial.contains(
            "Legacy Vibe API keys are retiring — press Enter to sign in with your Mistral account."
        ),
        "{initial}"
    );
    assert!(initial.contains("Enter"), "{initial}");
    assert!(initial.contains("sign in"), "{initial}");
    assert!(initial.contains("Ctrl+C"), "{initial}");
    assert!(initial.contains("quit"), "{initial}");
    assert!(!initial.contains("later"), "{initial}");
    assert!(!initial.contains("Esc"), "{initial}");

    let retried = render(Some(
        "Sign-in cancelled. Press Enter to retry, or Ctrl+C to quit.",
    ));
    assert!(
        retried.contains("Sign-in cancelled. Press Enter to retry, or Ctrl+C to quit."),
        "{retried}"
    );
}

#[test]
fn forced_mode_telemetry_includes_mode_on_action_and_completion() {
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let mut app = App::default();
    let (tx, mut rx) = mpsc::channel(16);
    app.telemetry_tx = Some(tx);
    app.oidc_migration.open = true;
    app.oidc_migration.mode = MigrationMode::Forced;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration.opened_at = Some(clock::now());

    oidc_migration::choose(&mut app, &client, 0);
    let action_event = rx.try_recv().expect("action telemetry");
    assert_eq!(
        action_event.name,
        telemetry::event::OIDC_MIGRATION_PROMPT_ACTION
    );
    assert_eq!(
        action_event.properties.get("action"),
        Some(&json!("accept"))
    );
    assert_eq!(action_event.properties.get("mode"), Some(&json!("forced")));

    // Completing forced sign-in closes the overlay and emits mode="forced".
    app.oidc_migration.open = true;
    app.oidc_migration.generation = 9;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 9,
            event: SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                stored_api_key_removal: Some(StoredApiKeyRemoval::Removed),
                shell_api_key_preserved: false,
                storage_notice: None,
            },
        },
    );
    assert!(!app.oidc_migration.open);
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));
    let outcome_event = rx.try_recv().expect("outcome telemetry");
    assert_eq!(outcome_event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(
        outcome_event.properties.get("outcome"),
        Some(&json!("completed"))
    );
    assert_eq!(outcome_event.properties.get("mode"), Some(&json!("forced")));
}
