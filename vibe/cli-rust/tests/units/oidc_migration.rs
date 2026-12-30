//! Pure logic tests for the OIDC soft-migration prompt state, gates, navigation, and events.

use std::sync::Arc;
use std::time::Duration;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use tokio::sync::mpsc;
use vibe_rs::app::{App, Severity};
use vibe_rs::clock;
use vibe_rs::event_loop;
use vibe_rs::focus::Focus;
use vibe_rs::message_queue::{Prompt, QueueItem};
use vibe_rs::oidc_migration::{self, cache, Event, Phase, SignInView};
use vibe_rs::server::{CliAuthMechanism, Client};
use vibe_rs::setup::auth::sign_in_flow::{SignInEvent, SignInStatus, StoredApiKeyRemoval};
use vibe_rs::telemetry;

use crate::common::entries::assistant;
use crate::setup_probe::{locked_and_keyring_disabled, EnvRestore};

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

#[test]
fn suppression_state_respects_cooldown_window() {
    assert!(!cache::is_suppressed_state(None, 1_000));
    assert!(cache::is_suppressed_state(Some(2_000), 1_000));
    assert!(!cache::is_suppressed_state(Some(2_000), 2_000));
    assert!(!cache::is_suppressed_state(Some(2_000), 3_000));
}

#[test]
fn server_offers_migration_requires_explicit_true() {
    assert!(oidc_migration::server_offers_migration(&json!({
        "offerOidcMigration": true
    })));
    assert!(oidc_migration::server_offers_migration(&json!({
        "status": "unavailable",
        "offerOidcMigration": true
    })));
    assert!(!oidc_migration::server_offers_migration(&json!({
        "offerOidcMigration": false
    })));
    assert!(!oidc_migration::server_offers_migration(&json!({
        "status": "ready"
    })));
    assert!(!oidc_migration::server_offers_migration(&json!({
        "status": "unavailable"
    })));
}

#[test]
fn should_offer_allows_unavailable_account_status_when_dual_provider_is_eligible() {
    // should_offer reads the cache.toml cooldown: point VIBE_HOME at a fresh dir so the read is hermetic.
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["VIBE_HOME"]);
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    let mut app = App::default();
    app.session.fresh_for_oidc_migration = true;
    let dual_provider_account = json!({
        "status": "unavailable",
        "plan": { "kind": "chat", "name": "INDIVIDUAL", "title": "Pro" },
        "apiKey": { "preview": "****2345", "scope": "vibe" },
        "offerOidcMigration": true
    });
    assert!(oidc_migration::should_offer(
        &app,
        &dual_provider_account,
        true,
        1_000
    ));
}

#[test]
fn should_offer_rejects_non_fresh_or_busy_or_non_tty_sessions() {
    let eligible_account = json!({ "offerOidcMigration": true });
    let ineligible_account = json!({ "offerOidcMigration": false });

    // Non-TTY rejected.
    let mut app = App::default();
    app.session.fresh_for_oidc_migration = true;
    assert!(!oidc_migration::should_offer(
        &app,
        &eligible_account,
        false,
        1_000
    ));

    // Non-fresh session (e.g. --resume, --continue, initial prompt) rejected.
    app.session.fresh_for_oidc_migration = false;
    assert!(!oidc_migration::should_offer(
        &app,
        &eligible_account,
        true,
        1_000
    ));

    // Server flag false rejected.
    app.session.fresh_for_oidc_migration = true;
    assert!(!oidc_migration::should_offer(
        &app,
        &ineligible_account,
        true,
        1_000
    ));

    // Already offered this session rejected.
    app.oidc_migration.offered_this_session = true;
    assert!(!oidc_migration::should_offer(
        &app,
        &eligible_account,
        true,
        1_000
    ));
    app.oidc_migration.offered_this_session = false;

    // Non-empty composer rejected so we never steal focus mid-typing.
    app.chat_input.input = "hello".to_owned();
    assert!(!oidc_migration::should_offer(
        &app,
        &eligible_account,
        true,
        1_000
    ));
    app.chat_input.input.clear();

    // Another surface focused rejected.
    app.theme_picker.open = true;
    assert!(!oidc_migration::should_offer(
        &app,
        &eligible_account,
        true,
        1_000
    ));
    app.theme_picker.open = false;

    // Queued prompt rejected.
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
        &eligible_account,
        true,
        1_000
    ));
    app.queue.items.clear();

    // Server history entries rejected.
    app.view
        .transcript
        .add(&assistant("m1", "hi").completed().wrapped());
    assert!(!oidc_migration::should_offer(
        &app,
        &eligible_account,
        true,
        1_000
    ));
}

#[tokio::test]
async fn typing_printable_text_dismisses_prompt_and_forwards_to_composer_even_during_input_guard() {
    let client = Arc::new(Client::stub());
    let mut app = App::default();
    app.oidc_migration.open = true;
    app.oidc_migration.offered_this_session = true;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration
        .list
        .select(oidc_migration::DEFAULT_CHOICE);
    app.oidc_migration.opened_at = Some(clock::now());
    assert_eq!(app.focus(), Focus::OidcMigration);

    // Non-printable and modified keys do not dismiss the prompt.
    event_loop::route_key(&mut app, &client, key(KeyCode::Up));
    event_loop::route_key(&mut app, &client, key(KeyCode::Down));
    event_loop::route_key(&mut app, &client, key(KeyCode::Tab));
    event_loop::route_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Char('x'), KeyModifiers::ALT),
    );
    assert!(app.oidc_migration.open);
    assert_eq!(app.chat_input.input, "");

    // Typing printable text closes the prompt immediately (even within the 400ms guard)
    // and forwards every character straight to the composer.
    for ch in "fix the failing test".chars() {
        event_loop::route_key(&mut app, &client, key(KeyCode::Char(ch)));
    }
    assert!(!app.oidc_migration.open);
    assert_eq!(app.focus(), Focus::Composer);
    assert_eq!(app.chat_input.input, "fix the failing test");
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));

    // A trailing Enter acts on the composer instead of launching OIDC sign-in.
    event_loop::route_key(&mut app, &client, key(KeyCode::Enter));
    assert!(!app.oidc_migration.open);
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));
}

#[test]
fn pasting_text_dismisses_prompt_and_forwards_to_composer_even_during_input_guard() {
    let client = Arc::new(Client::stub());
    let mut app = App::default();
    app.oidc_migration.open = true;
    app.oidc_migration.offered_this_session = true;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration.opened_at = Some(clock::now());

    // Empty paste does not dismiss the prompt.
    event_loop::route_paste(&mut app, &client, String::new());
    assert!(app.oidc_migration.open);

    event_loop::route_paste(&mut app, &client, "fix the failing test".into());
    assert!(!app.oidc_migration.open);
    assert_eq!(app.focus(), Focus::Composer);
    assert_eq!(app.chat_input.input, "fix the failing test");
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));

    // During SigningIn, typing and pasting do not dismiss the overlay.
    app.oidc_migration.open = true;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());
    app.chat_input.input.clear();
    event_loop::route_key(&mut app, &client, key(KeyCode::Char('a')));
    event_loop::route_paste(&mut app, &client, "more text".into());
    assert!(app.oidc_migration.open);
    assert_eq!(app.chat_input.input, "");
}

#[test]
fn input_guard_absorbs_enter_and_esc_during_grace_window() {
    let t0 = clock::now();
    assert!(oidc_migration::is_input_guarded_at(
        Some(t0),
        t0 + Duration::from_millis(399)
    ));
    assert!(!oidc_migration::is_input_guarded_at(
        Some(t0),
        t0 + oidc_migration::INPUT_GUARD
    ));
    assert!(!oidc_migration::is_input_guarded_at(None, t0));

    let client = Arc::new(Client::stub());
    let mut app = App::default();
    app.oidc_migration.open = true;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration
        .list
        .select(oidc_migration::DEFAULT_CHOICE);
    app.oidc_migration.opened_at = Some(clock::now());

    // Enter and Esc are ignored while inside the 400ms grace window.
    oidc_migration::handle_key(&mut app, &client, key(KeyCode::Enter));
    oidc_migration::handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(app.oidc_migration.open);
    assert!(matches!(app.oidc_migration.phase, Phase::Prompt));
    assert_eq!(app.oidc_migration.list.selected(), 0);
}

#[test]
fn apply_event_folds_device_flow_and_completion_rebinds_client_mechanism() {
    let client = Arc::new(Client::stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let mut app = App::default();
    let (tx, mut rx) = mpsc::channel(16);
    app.telemetry_tx = Some(tx);
    app.oidc_migration.open = true;
    app.oidc_migration.generation = 4;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    // Stale generation is ignored.
    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 3,
            event: SignInEvent::DeviceFlowStarted,
        },
    );
    if let Phase::SigningIn(view) = &app.oidc_migration.phase {
        assert!(!view.is_device_flow);
    }

    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 4,
            event: SignInEvent::DeviceCodeReady {
                verification_uri: "https://auth.mistral.ai/device".into(),
                verification_uri_complete: Some(
                    "https://auth.mistral.ai/device?user_code=ABCD-1234".into(),
                ),
                user_code: "ABCD-1234".into(),
                fallback_reason: None,
            },
        },
    );
    if let Phase::SigningIn(view) = &app.oidc_migration.phase {
        assert!(view.is_device_flow);
        assert_eq!(view.user_code.as_deref(), Some("ABCD-1234"));
    } else {
        panic!("expected SigningIn phase");
    }

    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 4,
            event: SignInEvent::StatusChanged(SignInStatus::Exchanging),
        },
    );
    if let Phase::SigningIn(view) = &app.oidc_migration.phase {
        assert_eq!(view.status, "Completing sign-in...");
    }

    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 4,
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
    let notice = app
        .overlays
        .notice
        .as_ref()
        .expect("inline completion notice");
    assert_eq!(notice.text, "Switched to Mistral account sign-in (OIDC)");
    assert_eq!(notice.severity, Severity::Information);
    let event = rx.try_recv().expect("outcome telemetry emitted");
    assert_eq!(event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
    assert_eq!(event.properties.get("outcome"), Some(&json!("completed")));
    assert_eq!(
        event.properties.get("api_key_removal"),
        Some(&json!("removed"))
    );
    assert!(!event.properties.contains_key("error_type"));
    assert!(!event.properties.contains_key("error_reason"));
}

#[test]
fn failed_poll_deserializes_error_classification_and_emits_on_outcome() {
    use vibe_rs::setup::auth::oidc::{OidcPoll, OidcStatus};

    let poll: OidcPoll = serde_json::from_value(json!({
        "status": "failed",
        "authorizationUrl": null,
        "detail": "OIDC sign-in failed",
        "errorType": "storage_error",
        "errorReason": "storage_error",
    }))
    .unwrap();
    assert_eq!(poll.status, OidcStatus::Failed);
    assert_eq!(poll.error_type.as_deref(), Some("storage_error"));
    assert_eq!(poll.error_reason.as_deref(), Some("storage_error"));

    // Older servers that omit errorType/errorReason still deserialize cleanly.
    let legacy_poll: OidcPoll = serde_json::from_value(json!({
        "status": "failed",
        "authorizationUrl": null,
        "detail": "Sign-in failed.",
    }))
    .unwrap();
    assert_eq!(legacy_poll.error_type, None);
    assert_eq!(legacy_poll.error_reason, None);
}

#[test]
fn apply_event_reports_kept_api_key_on_account_mismatch_and_unverified() {
    let client = Arc::new(Client::stub());
    for (removal, expected_wire, expected_substr) in [
        (
            StoredApiKeyRemoval::AccountMismatch,
            "account_mismatch",
            "belongs to a different workspace or account",
        ),
        (
            StoredApiKeyRemoval::Unverified,
            "unverified",
            "Could not verify account ownership",
        ),
        (
            StoredApiKeyRemoval::Failed,
            "failed",
            "Could not remove your local stored API key",
        ),
        (
            StoredApiKeyRemoval::Skipped,
            "skipped",
            "Your local API key was kept",
        ),
    ] {
        let mut app = App::default();
        let (tx, mut rx) = mpsc::channel(16);
        app.telemetry_tx = Some(tx);
        app.oidc_migration.open = true;
        app.oidc_migration.generation = 2;
        app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

        oidc_migration::apply_event(
            &mut app,
            &client,
            Event {
                generation: 2,
                event: SignInEvent::OidcCompleted {
                    cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                    stored_api_key_removal: Some(removal),
                    shell_api_key_preserved: false,
                    storage_notice: None,
                },
            },
        );
        let event = rx.try_recv().expect("outcome telemetry emitted");
        assert_eq!(event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
        assert_eq!(event.properties.get("outcome"), Some(&json!("completed")));
        assert_eq!(
            event.properties.get("api_key_removal"),
            Some(&json!(expected_wire))
        );
        let last_id = app
            .view
            .transcript
            .entry_count()
            .checked_sub(1)
            .and_then(|i| app.view.transcript.entry(i))
            .expect("status entry")
            .id
            .to_owned();
        let text = app
            .view
            .transcript
            .entry_raw(&last_id)
            .expect("raw entry")
            .to_string();
        assert!(
            text.contains(expected_substr),
            "expected {expected_substr:?} in {text}"
        );
        let notice = app.overlays.notice.as_ref().expect("inline warning notice");
        assert_eq!(notice.text, "Switched to Mistral account sign-in (OIDC)");
        assert_eq!(notice.severity, Severity::Warning);
    }
}

#[test]
fn apply_event_reports_shell_api_key_preserved_as_information() {
    let client = Arc::new(Client::stub());
    for (removal, expected_wire, expected_substr, expected_severity) in [
        (
            None,
            "skipped",
            "Your shell MISTRAL_API_KEY was left untouched for other tools.",
            Severity::Information,
        ),
        (
            Some(StoredApiKeyRemoval::Removed),
            "removed",
            "Removed your local stored API key; your shell MISTRAL_API_KEY was left untouched for other tools.",
            Severity::Information,
        ),
        (
            Some(StoredApiKeyRemoval::Skipped),
            "skipped",
            "Your local API key was kept; your shell MISTRAL_API_KEY was left untouched for other tools.",
            Severity::Warning,
        ),
        (
            Some(StoredApiKeyRemoval::AccountMismatch),
            "account_mismatch",
            "Your API key belongs to a different workspace or account and was kept; your shell MISTRAL_API_KEY was left untouched for other tools.",
            Severity::Warning,
        ),
        (
            Some(StoredApiKeyRemoval::Unverified),
            "unverified",
            "Could not verify account ownership, so your API key was kept; your shell MISTRAL_API_KEY was left untouched for other tools.",
            Severity::Warning,
        ),
    ] {
        let mut app = App::default();
        let (tx, mut rx) = mpsc::channel(16);
        app.telemetry_tx = Some(tx);
        app.oidc_migration.open = true;
        app.oidc_migration.generation = 3;
        app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

        oidc_migration::apply_event(
            &mut app,
            &client,
            Event {
                generation: 3,
                event: SignInEvent::OidcCompleted {
                    cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                    stored_api_key_removal: removal,
                    shell_api_key_preserved: true,
                    storage_notice: None,
                },
            },
        );
        let event = rx.try_recv().expect("outcome telemetry emitted");
        assert_eq!(event.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
        assert_eq!(event.properties.get("outcome"), Some(&json!("completed")));
        assert_eq!(
            event.properties.get("api_key_removal"),
            Some(&json!(expected_wire))
        );
        let last_id = app
            .view
            .transcript
            .entry_count()
            .checked_sub(1)
            .and_then(|i| app.view.transcript.entry(i))
            .expect("status entry")
            .id
            .to_owned();
        let text = app
            .view
            .transcript
            .entry_raw(&last_id)
            .expect("raw entry")
            .to_string();
        assert!(
            text.contains(expected_substr),
            "expected {expected_substr:?} in {text}"
        );
        let notice = app.overlays.notice.as_ref().expect("inline notice");
        assert_eq!(notice.severity, expected_severity);
    }
}

#[test]
fn account_is_payg_and_prompt_copy_distinguishes_chat_vs_payg() {
    use ratatui::backend::TestBackend;
    use ratatui::layout::Rect;
    use ratatui::Terminal;

    assert!(oidc_migration::account_is_payg(
        &json!({"plan": {"kind": "api", "name": "PAYG"}})
    ));
    assert!(!oidc_migration::account_is_payg(
        &json!({"plan": {"kind": "chat", "name": "INDIVIDUAL"}})
    ));
    assert!(!oidc_migration::account_is_payg(&json!({})));

    let render_prompt = |is_payg: bool| -> String {
        let mut app = App::default();
        app.oidc_migration.open = true;
        app.oidc_migration.is_payg_plan = is_payg;
        app.oidc_migration.phase = Phase::Prompt;
        let (w, h) = (100u16, 12u16);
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

    let chat_text = render_prompt(false);
    assert!(
        chat_text.contains("Personal Vibe API keys are being deprecated."),
        "{chat_text}"
    );

    let payg_text = render_prompt(true);
    assert!(
        !payg_text.contains("deprecated"),
        "PAYG prompt must not mention deprecation:\n{payg_text}"
    );
    assert!(
        payg_text.contains("Sign in with your Mistral account so we can deliver remote control"),
        "{payg_text}"
    );
}

#[test]
fn migration_select_tenant_phase_transitions_filters_pastes_and_surfaces_errors() {
    use ratatui::backend::TestBackend;
    use ratatui::layout::Rect;
    use ratatui::Terminal;
    use vibe_rs::setup::auth::oidc::{OidcTenantOption, OidcTenantRef};

    let client = Arc::new(Client::stub());
    let mut app = App::default();
    app.oidc_migration.open = true;
    app.oidc_migration.generation = 7;
    app.oidc_migration.phase = Phase::SigningIn(SignInView::default());

    let tenants = vec![
        OidcTenantOption {
            organization_id: "org-1".into(),
            organization_name: "Acme".into(),
            workspace_id: "ws-1".into(),
            workspace_name: "Default".into(),
        },
        OidcTenantOption {
            organization_id: "org-2".into(),
            organization_name: "Beta".into(),
            workspace_id: "ws-2a".into(),
            workspace_name: "Prod".into(),
        },
        OidcTenantOption {
            organization_id: "org-2".into(),
            organization_name: "Beta".into(),
            workspace_id: "ws-2b".into(),
            workspace_name: "Staging".into(),
        },
    ];
    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 7,
            event: SignInEvent::OidcTenantSelectionRequired {
                attempt_id: "attempt-7".into(),
                tenants,
                current: Some(OidcTenantRef {
                    organization_id: Some("org-1".into()),
                    workspace_id: Some("ws-1".into()),
                }),
                // Suggested org wins over current so multi-workspace paid org is pre-highlighted!
                suggested: Some(OidcTenantRef {
                    organization_id: Some("org-2".into()),
                    workspace_id: None,
                }),
                storage_notice: None,
            },
        },
    );
    assert!(matches!(app.oidc_migration.phase, Phase::SelectTenant(_)));
    assert_eq!(app.oidc_migration.active_list().selected(), 1);

    let (w, h) = (100u16, 16u16);
    let mut terminal = Terminal::new(TestBackend::new(w, h)).unwrap();
    terminal
        .draw(|f| vibe_rs::ui::oidc_migration::draw(&mut app, f, Rect::new(0, 0, w, h)))
        .unwrap();
    let frame: String = (0..h)
        .map(|y| {
            (0..w)
                .map(|x| terminal.backend().buffer()[(x, y)].symbol())
                .collect::<String>()
        })
        .collect::<Vec<_>>()
        .join("\n");
    assert!(frame.contains("Choose organization & workspace"), "{frame}");
    assert!(frame.contains("Organizations"), "{frame}");
    assert!(frame.contains("Workspaces"), "{frame}");
    assert!(frame.contains('│'), "{frame}");
    assert!(frame.contains("Acme"), "{frame}");
    assert!(frame.contains("Beta (2)"), "{frame}");
    assert!(frame.contains("Staging"), "{frame}");
    assert!(frame.contains("Prod"), "{frame}");
    assert!(frame.contains("↑↓ navigate"), "{frame}");
    assert!(frame.contains("→/Enter workspaces"), "{frame}");
    assert!(frame.contains("Esc skip"), "{frame}");

    // Wheel scrolling wraps selection during Phase::SelectTenant.
    oidc_migration::wheel(&mut app, true);
    assert_eq!(app.oidc_migration.active_list().selected(), 0);
    oidc_migration::wheel(&mut app, false);
    assert_eq!(app.oidc_migration.active_list().selected(), 1);

    // Paste into filter works during Phase::SelectTenant and strips control chars.
    assert!(oidc_migration::paste(&mut app, "a\tc\n"));
    assert_eq!(app.oidc_migration.active_list().selected(), 0);
    if let Phase::SelectTenant(view) = &app.oidc_migration.phase {
        assert_eq!(view.picker.org_filter, "ac");
        assert_eq!(view.picker.org_rows().len(), 1);
    } else {
        panic!("expected Phase::SelectTenant");
    }
    oidc_migration::handle_key(&mut app, &client, key(KeyCode::Esc));
    if let Phase::SelectTenant(view) = &app.oidc_migration.phase {
        assert!(view.picker.org_filter.is_empty());
    } else {
        panic!("expected Phase::SelectTenant");
    }

    // RPC error surfaces inline on Phase::SelectTenant instead of faking completion.
    if let Phase::SelectTenant(view) = &mut app.oidc_migration.phase {
        view.submitting = true;
    }
    oidc_migration::apply_event(
        &mut app,
        &client,
        Event {
            generation: 7,
            event: SignInEvent::OidcTenantSelectionFailed {
                message: "network error".into(),
            },
        },
    );
    assert!(app.oidc_migration.open);
    if let Phase::SelectTenant(view) = &app.oidc_migration.phase {
        assert!(!view.submitting);
        assert_eq!(view.picker.error.as_deref(), Some("network error"));
    } else {
        panic!("expected Phase::SelectTenant");
    }
}

#[test]
fn completed_poll_deserializes_and_renders_storage_fallback_notice_once() {
    use vibe_rs::setup::auth::oidc::{OidcPoll, OidcStatus};

    let notice = "macOS Keychain is not available over SSH: tokens are stored in ~/.vibe/oidc_tokens.json (0600). Set VIBE_TOKEN_STORE=keyring to refuse this, or memory to keep them in memory only.";
    let poll: OidcPoll = serde_json::from_value(json!({
        "status": "completed",
        "authorizationUrl": null,
        "cliAuthMechanism": "oidc",
        "storageNotice": notice,
    }))
    .unwrap();
    assert_eq!(poll.status, OidcStatus::Completed);
    assert_eq!(poll.storage_notice.as_deref(), Some(notice));

    let client = Arc::new(Client::stub());
    let mut app = App::default();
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
                stored_api_key_removal: None,
                shell_api_key_preserved: false,
                storage_notice: poll.storage_notice,
            },
        },
    );
    let rendered: Vec<String> = (0..app.view.transcript.entry_count())
        .filter_map(|i| app.view.transcript.entry(i))
        .filter_map(|e| app.view.transcript.entry_raw(e.id))
        .map(ToString::to_string)
        .collect();
    assert_eq!(
        rendered
            .iter()
            .filter(|t| t.contains("macOS Keychain is not available over SSH"))
            .count(),
        1
    );
}
