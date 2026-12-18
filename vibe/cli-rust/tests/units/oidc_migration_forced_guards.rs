//! Pure regression tests for forced OIDC migration deferral, deferred guard, focus precedence, and exit telemetry.

use std::sync::Arc;
use std::time::Duration;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::event_loop;
use vibe_rs::focus::{self, Focus};
use vibe_rs::message_queue::{Prompt, QueueItem};
use vibe_rs::oidc_migration::{self, MigrationMode, Phase, SignInView};
use vibe_rs::oidc_recovery::{self, Phase as RecoveryPhase, RecoveryReason};
use vibe_rs::provider_key;
use vibe_rs::server::{CliAuthMechanism, Client};
use vibe_rs::setup::auth::sign_in_flow::SignInEvent;
use vibe_rs::telemetry;

fn dummy_queue_item() -> QueueItem {
    QueueItem {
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
    }
}

#[test]
fn pending_forced_migration_opens_as_soon_as_active_turn_and_queue_clear_with_deferred_guard() {
    let mut app = App::default();
    let (tx, mut rx) = mpsc::channel(8);
    app.telemetry_tx = Some(tx);
    app.oidc_migration.pending_forced = true;
    app.session.active_turn_id = Some("turn-1".into());
    app.queue.items.push(dummy_queue_item());

    // Busy with turn + queue: stays deferred.
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(!app.oidc_migration.open);
    assert!(app.oidc_migration.pending_forced);

    // Turn ends while queue still has items: stays deferred.
    app.session.active_turn_id = None;
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(!app.oidc_migration.open);
    assert!(app.oidc_migration.pending_forced);

    // Queue drains: forced prompt opens with the longer deferred input guard and prompt_shown telemetry.
    app.queue.items.clear();
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(app.oidc_migration.is_forced_open());
    assert!(app.oidc_migration.deferred_open);
    assert!(!app.oidc_migration.pending_forced);
    assert!(app.oidc_migration.offered_this_session);
    assert_eq!(app.focus(), Focus::OidcMigration);

    let opened_at = app.oidc_migration.opened_at.expect("opened_at recorded");
    assert!(oidc_migration::is_input_guarded_with(
        Some(opened_at),
        oidc_migration::DEFERRED_INPUT_GUARD,
        opened_at + oidc_migration::INPUT_GUARD,
    ));
    assert!(oidc_migration::is_input_guarded_with(
        Some(opened_at),
        oidc_migration::DEFERRED_INPUT_GUARD,
        opened_at + (oidc_migration::DEFERRED_INPUT_GUARD - Duration::from_millis(1)),
    ));
    assert!(!oidc_migration::is_input_guarded_with(
        Some(opened_at),
        oidc_migration::DEFERRED_INPUT_GUARD,
        opened_at + oidc_migration::DEFERRED_INPUT_GUARD,
    ));

    let shown = rx.try_recv().expect("prompt_shown telemetry");
    assert_eq!(shown.name, telemetry::event::OIDC_MIGRATION_PROMPT_SHOWN);
    assert_eq!(shown.properties.get("mode"), Some(&json!("forced")));
}

#[test]
fn pending_forced_migration_does_not_open_over_closed_server_and_clears_when_server_stops_requiring(
) {
    let mut app = App::default();
    app.oidc_migration.pending_forced = true;
    app.server_closed = true;
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(!app.oidc_migration.open);
    assert!(app.oidc_migration.pending_forced);

    // A fresh account/read with no migration offer clears pending_forced.
    app.server_closed = false;
    oidc_migration::maybe_open(&mut app, &json!({ "offerOidcMigration": false }));
    assert!(!app.oidc_migration.pending_forced);
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(!app.oidc_migration.open);
}

#[test]
fn forced_oidc_migration_takes_focus_over_modals_and_blocks_shift_tab_agent_cycling() {
    let mut app = App::default();
    app.config_screen.open = true;
    app.sessions_page.open = true;
    app.context_app.open = true;
    app.oidc_migration.open = true;

    // Soft mode preserves existing precedence (below Config / SessionsPage / ContextApp).
    app.oidc_migration.mode = MigrationMode::Soft;
    assert_eq!(app.focus(), Focus::Config);
    assert!(focus::tab_navigates(&app), "Tab switches the /config panes");

    // Forced mode takes precedence over every session modal/picker (only Trust ranks above it).
    app.oidc_migration.mode = MigrationMode::Forced;
    assert_eq!(app.focus(), Focus::OidcMigration);
    assert!(focus::tab_navigates(&app));

    app.trust.open = true;
    assert_eq!(app.focus(), Focus::Trust);
}

#[test]
fn ctrl_c_during_forced_signing_in_exits_and_cancels_in_flight_attempt_once() {
    let client = Arc::new(Client::stub());
    let mut app = App::default();
    let (tx, mut rx) = mpsc::channel(8);
    app.telemetry_tx = Some(tx);
    app.oidc_migration.open = true;
    app.oidc_migration.mode = MigrationMode::Forced;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    let exit = event_loop::route_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL),
    );
    assert!(exit);
    assert!(app.oidc_migration.cancel.is_none());
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));

    let cancel_event = rx.try_recv().expect("cancelled outcome telemetry");
    assert_eq!(cancel_event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(
        cancel_event.properties.get("outcome"),
        Some(&json!("cancelled"))
    );
    assert_eq!(cancel_event.properties.get("mode"), Some(&json!("forced")));

    // Second cancel_for_exit (from EventLoop::run teardown) is idempotent and never emits a spurious quit.
    oidc_migration::cancel_for_exit(&mut app, &client);
    assert!(rx.try_recv().is_err());
}

#[test]
fn ctrl_c_during_forced_prompt_emits_quit_action_telemetry_once_and_soft_mode_does_not() {
    let client = Arc::new(Client::stub());
    let mut app = App::default();
    let (tx, mut rx) = mpsc::channel(8);
    app.telemetry_tx = Some(tx);
    app.oidc_migration.open = true;
    app.oidc_migration.mode = MigrationMode::Forced;
    app.oidc_migration.phase = Phase::Prompt;

    let exit = event_loop::route_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL),
    );
    assert!(exit);

    let quit_event = rx.try_recv().expect("quit prompt_action telemetry");
    assert_eq!(
        quit_event.name,
        telemetry::event::OIDC_MIGRATION_PROMPT_ACTION
    );
    assert_eq!(quit_event.properties.get("action"), Some(&json!("quit")));
    assert_eq!(quit_event.properties.get("mode"), Some(&json!("forced")));

    // Second cancel_for_exit (EventLoop::run teardown) is idempotent.
    oidc_migration::cancel_for_exit(&mut app, &client);
    assert!(rx.try_recv().is_err());

    // Soft prompt does not emit forced quit telemetry on cancel_for_exit.
    let mut soft_app = App::default();
    let (soft_tx, mut soft_rx) = mpsc::channel(8);
    soft_app.telemetry_tx = Some(soft_tx);
    soft_app.oidc_migration.open = true;
    soft_app.oidc_migration.mode = MigrationMode::Soft;
    soft_app.oidc_migration.phase = Phase::Prompt;
    oidc_migration::cancel_for_exit(&mut soft_app, &client);
    assert!(soft_rx.try_recv().is_err());
}

#[test]
fn forced_migration_never_opens_over_active_oidc_recovery_prompt_or_sign_in() {
    let client = Arc::new(Client::stub());
    let mut app = App::default();
    let forced_account = json!({ "offerOidcMigration": true, "oidcMigrationMode": "forced" });
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    app.oidc_recovery.phase = RecoveryPhase::SigningIn(oidc_recovery::SignInView {
        status: "Waiting for browser sign-in...".into(),
        ..Default::default()
    });
    app.oidc_recovery.generation = 7;
    app.oidc_migration.pending_forced = true;

    // Direct eligibility and deferred open both refuse while 401 recovery is open.
    assert!(!oidc_migration::should_offer(
        &app,
        &forced_account,
        true,
        0
    ));
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(!app.oidc_migration.open && app.oidc_migration.pending_forced);
    assert!(!app.oidc_migration.offered_this_session && app.oidc_recovery.open);
    assert_eq!(app.oidc_recovery.generation, 7);
    assert!(matches!(
        app.oidc_recovery.phase,
        RecoveryPhase::SigningIn(_)
    ));
    assert_eq!(app.focus(), Focus::OidcRecovery);

    // Completing recovery clears pending_forced so redraw never flashes forced migration before post_ready.
    oidc_recovery::apply_event(
        &mut app,
        &client,
        oidc_recovery::Event {
            generation: 7,
            event: SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                stored_api_key_removal: None,
                shell_api_key_preserved: false,
                storage_notice: None,
            },
        },
    );
    assert!(!app.oidc_recovery.open && !app.oidc_migration.pending_forced);
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(!app.oidc_migration.open);

    // If recovery is dismissed without signing in, deferred forced migration opens once recovery closes.
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    app.oidc_migration.pending_forced = true;
    oidc_migration::maybe_open_pending_forced(&mut app);
    oidc_recovery::dismiss(&mut app);
    assert!(!app.oidc_recovery.open && !app.oidc_migration.open);
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(app.oidc_migration.is_forced_open() && app.oidc_migration.deferred_open);
    assert_eq!(app.focus(), Focus::OidcMigration);
}

#[test]
fn forced_migration_defers_over_recovery_api_key_entry_and_clears_on_save() {
    let client = Arc::new(Client::stub());
    let mut app = App::default();
    let forced_account = json!({ "offerOidcMigration": true, "oidcMigrationMode": "forced" });
    oidc_recovery::open_with_reason(&mut app, RecoveryReason::StoredApiKey);
    app.oidc_migration.pending_forced = true;

    // Option 1 closes oidc_recovery and opens provider_key; forced migration must not hijack it.
    oidc_recovery::choose(&mut app, &client, 1);
    assert!(!app.oidc_recovery.open && app.provider_key.open);
    assert!(!oidc_migration::should_offer(
        &app,
        &forced_account,
        true,
        0
    ));
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(!app.oidc_migration.open && app.oidc_migration.pending_forced);
    assert_eq!(app.focus(), Focus::ProviderKey);

    // Saving a Mistral API key clears stale pending_forced so redraw waits for post_ready.
    let prompt_id = app.provider_key.prompt_id.clone();
    provider_key::apply_event(
        &mut app,
        &client,
        provider_key::Event {
            prompt_id,
            outcome: Ok(()),
            error_type: None,
            config: None,
            cli_auth_mechanism: Some(CliAuthMechanism::ApiKey),
        },
    );
    assert!(!app.provider_key.open && !app.oidc_migration.pending_forced);
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(!app.oidc_migration.open);

    // Cancelling provider_key without saving keeps pending_forced so deferred forced migration opens.
    provider_key::ask_for_mistral(&mut app);
    app.oidc_migration.pending_forced = true;
    provider_key::close(&mut app);
    oidc_migration::maybe_open_pending_forced(&mut app);
    assert!(app.oidc_migration.is_forced_open() && app.focus() == Focus::OidcMigration);
}
