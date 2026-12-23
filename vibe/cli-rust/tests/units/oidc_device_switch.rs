//! Unit tests for VIBE-7482 (`--setup` device-code option) and VIBE-7483 (`d` flow switch).

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::Terminal;
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::oidc_migration::{
    self, Event as MigrationEvent, MigrationMode, Phase as MigrationPhase,
    SignInView as MigrationSignInView,
};
use vibe_rs::oidc_recovery::{
    self, Event as RecoveryEvent, Phase as RecoveryPhase, RecoveryReason,
    SignInView as RecoverySignInView,
};
use vibe_rs::server::Client;
use vibe_rs::setup::auth::rpc::{OidcFlow, SetupStatus};
use vibe_rs::setup::auth::sign_in_flow::{SignInEvent, SignInStatus};
use vibe_rs::setup::wizard::paint;
use vibe_rs::setup::wizard::sign_in::{apply_sign_in_event, apply_wizard_sign_in_event};
use vibe_rs::setup::wizard::{self, screens, Action, OnboardingState, Screen};
use vibe_rs::{telemetry, ui};

fn key(code: KeyCode) -> KeyEvent {
    KeyEvent::new(code, KeyModifiers::NONE)
}

fn render_wizard(wizard: &mut OnboardingState, width: u16, height: u16) -> String {
    let mut app = App::default();
    let mut terminal = Terminal::new(TestBackend::new(width, height)).unwrap();
    terminal
        .draw(|frame| paint::draw(&mut app, wizard, frame, Rect::new(0, 0, width, height)))
        .unwrap();
    (0..height)
        .map(|y| {
            (0..width)
                .map(|x| terminal.backend().buffer()[(x, y)].symbol())
                .collect::<String>()
        })
        .collect::<Vec<_>>()
        .join("\n")
}

fn render_bottom(
    app: &mut App,
    draw_fn: fn(&mut App, &mut ratatui::Frame, Rect),
    width: u16,
    height: u16,
) -> String {
    let mut terminal = Terminal::new(TestBackend::new(width, height)).unwrap();
    terminal
        .draw(|frame| draw_fn(app, frame, Rect::new(0, 0, width, height)))
        .unwrap();
    (0..height)
        .map(|y| {
            (0..width)
                .map(|x| terminal.backend().buffer()[(x, y)].symbol())
                .collect::<String>()
        })
        .collect::<Vec<_>>()
        .join("\n")
}

fn seeded_setup(oidc_flow: Option<&str>) -> OnboardingState {
    let fixture: serde_json::Value =
        serde_json::from_str(include_str!("../onboarding_common/setup_wire.json")).unwrap();
    let mut frame = fixture["statusResponse"].clone();
    frame["oidcEnabled"] = json!(true);
    if let Some(flow) = oidc_flow {
        frame["oidcFlow"] = json!(flow);
    }
    let status: SetupStatus = serde_json::from_value(frame).unwrap();
    let mut state = OnboardingState {
        open: true,
        offers_provider_choice: true,
        screen: Screen::AuthMethod,
        ..Default::default()
    };
    wizard::seed(&mut state, &status);
    state.screen = Screen::AuthMethod;
    state
}

#[test]
fn setup_auth_method_exposes_three_options_and_auto_highlights_default_flow() {
    let mut browser = seeded_setup(Some("browser"));
    assert!(browser.offers_device_code_option());
    assert_eq!(browser.auth_method_selected, 0);
    let browser_frame = render_wizard(&mut browser, 80, 32);
    assert!(browser_frame.contains("Launch browser"), "{browser_frame}");
    assert!(
        browser_frame.contains("Sign in with a device code"),
        "{browser_frame}"
    );
    assert!(browser_frame.contains("Use an API key"), "{browser_frame}");

    // Down wraps cleanly across all three options: 0 -> 1 -> 2 -> 0.
    screens::handle_key(&mut browser, key(KeyCode::Down));
    assert_eq!(browser.auth_method_selected, 1);
    screens::handle_key(&mut browser, key(KeyCode::Down));
    assert_eq!(browser.auth_method_selected, 2);
    screens::handle_key(&mut browser, key(KeyCode::Down));
    assert_eq!(browser.auth_method_selected, 0);

    // Headless/SSH (`oidcFlow: "device"`) highlights option 1 by default.
    let mut device = seeded_setup(Some("device"));
    assert!(device.offers_device_code_option());
    assert_eq!(device.auth_method_selected, 1);
    let device_frame = render_wizard(&mut device, 80, 32);
    assert!(device_frame.contains("Launch browser"), "{device_frame}");
    assert!(
        device_frame.contains("Sign in with a device code"),
        "{device_frame}"
    );
    assert!(device_frame.contains("Use an API key"), "{device_frame}");

    // Standard 24-row terminal fits all three cards without panicking or hiding cards.
    let compact = render_wizard(&mut device, 80, 24);
    assert!(compact.contains("Launch browser"), "{compact}");
    assert!(compact.contains("Sign in with a device code"), "{compact}");
    assert!(compact.contains("Use an API key"), "{compact}");
}

#[test]
fn setup_selecting_device_code_starts_explicit_device_flow_and_esc_returns_to_auth_method() {
    let mut state = seeded_setup(Some("browser"));
    screens::handle_key(&mut state, key(KeyCode::Down));
    assert_eq!(state.auth_method_selected, 1);
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Enter)),
        Some(Action::StartBrowserSignIn)
    ));
    assert_eq!(state.screen, Screen::BrowserSignIn);
    assert_eq!(state.oidc_flow_override, Some(OidcFlow::Device));
    assert!(state.direct_device_sign_in);
    assert_eq!(state.sign_in_target_selected, 0);

    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Esc)),
        Some(Action::AbortSignIn)
    ));
    assert_eq!(state.screen, Screen::AuthMethod);
    assert_eq!(state.oidc_flow_override, None);
    assert!(!state.direct_device_sign_in);
}

#[test]
fn setup_browser_override_over_device_default_sets_explicit_browser_and_clears_on_back() {
    let mut state = seeded_setup(Some("device"));
    assert_eq!(state.auth_method_selected, 1);
    screens::handle_key(&mut state, key(KeyCode::Up));
    assert_eq!(state.auth_method_selected, 0);
    assert!(screens::handle_key(&mut state, key(KeyCode::Enter)).is_none());
    assert_eq!(state.screen, Screen::SignInTarget);
    assert_eq!(state.oidc_flow_override, Some(OidcFlow::Browser));

    // Target screen uses browser copy when Launch browser was explicitly chosen.
    let target_frame = render_wizard(&mut state, 80, 28);
    assert!(target_frame.contains("Launch browser"), "{target_frame}");
    assert!(
        !target_frame.contains("with a code in any browser"),
        "{target_frame}"
    );

    // Entering BrowserSignIn and backing out with Esc returns to SignInTarget ("Launch browser")
    // while preserving the explicit browser override so re-entering Mistral AI does not flip to device.
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Enter)),
        Some(Action::StartBrowserSignIn)
    ));
    assert_eq!(state.screen, Screen::BrowserSignIn);
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Esc)),
        Some(Action::AbortSignIn)
    ));
    assert_eq!(state.screen, Screen::SignInTarget);
    assert_eq!(state.oidc_flow_override, Some(OidcFlow::Browser));

    // Backing out to AuthMethod clears the override.
    assert!(screens::handle_key(&mut state, key(KeyCode::Esc)).is_none());
    assert_eq!(state.screen, Screen::AuthMethod);
    assert_eq!(state.oidc_flow_override, None);

    // Selecting Launch browser on a local display keeps auto (None) for callback_bind_error fallback.
    let mut local = seeded_setup(Some("browser"));
    assert!(screens::handle_key(&mut local, key(KeyCode::Enter)).is_none());
    assert_eq!(local.screen, Screen::SignInTarget);
    assert_eq!(local.oidc_flow_override, None);
}

#[test]
fn onboarding_browser_waiting_screen_offers_d_switch_only_for_active_browser_oidc() {
    let mut state = seeded_setup(Some("browser"));
    state.screen = Screen::BrowserSignIn;
    // Before setup/oidc-start returns a URL while pending, d is not yet offered.
    assert!(!state.can_switch_to_device_flow());
    assert!(screens::handle_key(&mut state, key(KeyCode::Char('d'))).is_none());
    // On an early start error (even without a sign-in URL), d is offered to recover via device flow.
    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::Failed {
            message: "browser failed to open".into(),
            error_type: None,
            error_reason: None,
        },
    );
    assert!(state.can_switch_to_device_flow());
    state.browser_sign_in = Default::default();

    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::Started {
            sign_in_url: "https://auth.mistral.ai/authorize?state=abc".into(),
        },
    );
    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::StatusChanged(SignInStatus::Waiting),
    );
    assert!(state.can_switch_to_device_flow());
    let frame = render_wizard(&mut state, 80, 28);
    assert!(frame.contains("d use device code"), "{frame}");

    // Modified d (Ctrl+D / Alt+D) does not switch.
    assert!(screens::handle_key(
        &mut state,
        KeyEvent::new(KeyCode::Char('d'), KeyModifiers::CONTROL)
    )
    .is_none());
    assert!(screens::handle_key(
        &mut state,
        KeyEvent::new(KeyCode::Char('d'), KeyModifiers::ALT)
    )
    .is_none());

    // Plain d triggers SwitchToDeviceFlow and sets explicit Device override.
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Char('d'))),
        Some(Action::SwitchToDeviceFlow)
    ));
    assert_eq!(state.oidc_flow_override, Some(OidcFlow::Device));

    // Once in device flow, d is ignored and hidden.
    state.browser_sign_in.device_flow = true;
    assert!(!state.can_switch_to_device_flow());
    assert!(screens::handle_key(&mut state, key(KeyCode::Char('d'))).is_none());
    let dev_frame = render_wizard(&mut state, 80, 28);
    assert!(!dev_frame.contains("d use device code"), "{dev_frame}");

    // Legacy non-OIDC browser sign-in never offers d.
    let mut legacy = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    assert!(!legacy.can_switch_to_device_flow());
    assert!(screens::handle_key(&mut legacy, key(KeyCode::Char('d'))).is_none());
    let legacy_frame = render_wizard(&mut legacy, 80, 28);
    assert!(
        !legacy_frame.contains("d use device code"),
        "{legacy_frame}"
    );
}

#[test]
fn setup_three_options_render_without_panicking_in_small_terminals() {
    for width in [3u16, 12, 40, 80] {
        for height in 1..=30u16 {
            let mut state = seeded_setup(Some("device"));
            let _ = render_wizard(&mut state, width, height);
        }
    }
}

#[tokio::test]
async fn migration_d_switches_to_device_flow_preserving_forced_mode_and_ignoring_stale_events() {
    for mode in [MigrationMode::Soft, MigrationMode::Forced] {
        let mut app = App::default();
        let (tx, _rx) = tokio::sync::mpsc::channel(16);
        let (tel_tx, mut tel_rx) = tokio::sync::mpsc::channel(16);
        app.events = Some(tx);
        app.telemetry_tx = Some(tel_tx);
        app.oidc_migration.open = true;
        app.oidc_migration.mode = mode;
        app.oidc_migration.consecutive_unavailable_failures = 1;
        app.oidc_migration.generation = 4;
        app.oidc_migration.phase = MigrationPhase::SigningIn(MigrationSignInView {
            is_device_flow: false,
            sign_in_url: Some("https://auth.mistral.ai/authorize?state=mig".into()),
            status: "Waiting for browser sign-in...".into(),
            ..Default::default()
        });

        let browser_frame = render_bottom(&mut app, ui::oidc_migration::draw, 90, 12);
        assert!(
            browser_frame.contains("d use device code"),
            "{browser_frame}"
        );

        let client = Arc::new(Client::stub());
        oidc_migration::handle_key(&mut app, &client, key(KeyCode::Char('d')));

        assert_eq!(app.oidc_migration.generation, 5);
        assert!(app.oidc_migration.open);
        assert_eq!(app.oidc_migration.mode, mode);
        assert_eq!(app.oidc_migration.consecutive_unavailable_failures, 1);
        let switch_ev = tel_rx
            .try_recv()
            .expect("switching to device flow must emit switch_to_device prompt_action");
        assert_eq!(
            switch_ev.name,
            telemetry::event::OIDC_MIGRATION_PROMPT_ACTION
        );
        assert_eq!(
            switch_ev.properties.get("action"),
            Some(&json!("switch_to_device"))
        );
        assert_eq!(
            switch_ev.properties.get("mode"),
            Some(&json!(mode.as_wire()))
        );
        assert!(
            tel_rx.try_recv().is_err(),
            "switching to device flow must not record spurious cancelled/failed outcome"
        );
        match &app.oidc_migration.phase {
            MigrationPhase::SigningIn(view) => {
                assert!(view.is_device_flow);
                assert!(view.sign_in_url.is_none());
                assert!(!view.can_switch_to_device_flow());
            }
            _ => panic!("expected SigningIn phase after switching to device flow"),
        }

        // Stale browser failure/start events from generation 4 are dropped.
        oidc_migration::apply_event(
            &mut app,
            &client,
            MigrationEvent {
                generation: 4,
                event: SignInEvent::Failed {
                    message: "stale browser error".into(),
                    error_type: Some("unexpected_error".into()),
                    error_reason: Some("browser_timeout".into()),
                },
            },
        );
        assert!(app.oidc_migration.open);
        assert!(matches!(
            app.oidc_migration.phase,
            MigrationPhase::SigningIn(_)
        ));
        assert!(tel_rx.try_recv().is_err());

        // Exchanging disables d on browser screen.
        app.oidc_migration.phase = MigrationPhase::SigningIn(MigrationSignInView {
            is_device_flow: false,
            finishing: true,
            sign_in_url: Some("https://auth.mistral.ai/authorize?state=mig".into()),
            status: "Completing sign-in...".into(),
            ..Default::default()
        });
        let finishing_frame = render_bottom(&mut app, ui::oidc_migration::draw, 90, 12);
        assert!(
            !finishing_frame.contains("d use device code"),
            "{finishing_frame}"
        );
        let gen_before = app.oidc_migration.generation;
        oidc_migration::handle_key(&mut app, &client, key(KeyCode::Char('d')));
        assert_eq!(app.oidc_migration.generation, gen_before);
    }
}

#[tokio::test]
async fn recovery_d_switches_to_device_flow_preserving_reason_and_ignoring_stale_events() {
    for reason in [RecoveryReason::StoredApiKey, RecoveryReason::ExpiredSignIn] {
        let mut app = App::default();
        let (tx, _rx) = tokio::sync::mpsc::channel(16);
        let (tel_tx, mut tel_rx) = tokio::sync::mpsc::channel(16);
        app.events = Some(tx);
        app.telemetry_tx = Some(tel_tx);
        app.oidc_recovery.open = true;
        app.oidc_recovery.reason = reason;
        app.oidc_recovery.generation = 7;
        app.oidc_recovery.phase = RecoveryPhase::SigningIn(RecoverySignInView {
            is_device_flow: false,
            sign_in_url: Some("https://auth.mistral.ai/authorize?state=rec".into()),
            status: "Waiting for browser sign-in...".into(),
            ..Default::default()
        });

        let browser_frame = render_bottom(&mut app, ui::oidc_recovery::draw, 90, 12);
        assert!(
            browser_frame.contains("d use device code"),
            "{browser_frame}"
        );

        let client = Arc::new(Client::stub());
        oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Char('d')));

        assert_eq!(app.oidc_recovery.generation, 8);
        assert!(app.oidc_recovery.open);
        assert_eq!(app.oidc_recovery.reason, reason);
        let switch_ev = tel_rx
            .try_recv()
            .expect("switching to device flow must emit switch_to_device prompt_action");
        assert_eq!(
            switch_ev.name,
            telemetry::event::OIDC_RECOVERY_PROMPT_ACTION
        );
        assert_eq!(
            switch_ev.properties.get("action"),
            Some(&json!("switch_to_device"))
        );
        assert_eq!(
            switch_ev.properties.get("reason"),
            Some(&json!(reason.as_wire()))
        );
        assert!(
            tel_rx.try_recv().is_err(),
            "switching to device flow must not record spurious cancelled/failed outcome"
        );
        match &app.oidc_recovery.phase {
            RecoveryPhase::SigningIn(view) => {
                assert!(view.is_device_flow);
                assert!(view.sign_in_url.is_none());
                assert!(!view.can_switch_to_device_flow());
            }
            _ => panic!("expected SigningIn phase after switching to device flow"),
        }

        // Stale browser event from generation 7 is ignored.
        oidc_recovery::apply_event(
            &mut app,
            &client,
            RecoveryEvent {
                generation: 7,
                event: SignInEvent::Failed {
                    message: "stale browser error".into(),
                    error_type: None,
                    error_reason: None,
                },
            },
        );
        assert!(app.oidc_recovery.open);
        assert!(tel_rx.try_recv().is_err());
    }
}

#[test]
fn migration_cancel_timeout_shows_retryable_prompt_without_outcome_cooldown_or_bypass() {
    use vibe_rs::server::CliAuthMechanism;
    use vibe_rs::setup::auth::oidc::CANCEL_TIMEOUT_REASON;

    for mode in [MigrationMode::Soft, MigrationMode::Forced] {
        let client = Arc::new(Client::stub());
        client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
        let mut app = App::default();
        let (tel_tx, mut tel_rx) = tokio::sync::mpsc::channel(16);
        app.telemetry_tx = Some(tel_tx);
        app.oidc_migration.open = true;
        app.oidc_migration.mode = mode;
        app.oidc_migration.generation = 4;
        // One step below the forced bypass threshold so any spurious increment triggers bypass.
        app.oidc_migration.consecutive_unavailable_failures =
            oidc_migration::UNAVAILABLE_BYPASS_THRESHOLD - 1;
        app.oidc_migration.phase = MigrationPhase::SigningIn(MigrationSignInView {
            is_device_flow: true,
            status: "Starting device sign-in...".into(),
            ..Default::default()
        });

        oidc_migration::apply_event(
            &mut app,
            &client,
            MigrationEvent {
                generation: 4,
                event: SignInEvent::Failed {
                    message: "Previous sign-in took too long to cancel. Please try again.".into(),
                    error_type: Some("client_error".into()),
                    error_reason: Some(CANCEL_TIMEOUT_REASON.into()),
                },
            },
        );

        assert!(app.oidc_migration.open, "mode={mode:?} must stay open");
        assert!(matches!(app.oidc_migration.phase, MigrationPhase::Prompt));
        assert_eq!(app.oidc_migration.generation, 4);
        assert_eq!(
            app.oidc_migration.consecutive_unavailable_failures,
            oidc_migration::UNAVAILABLE_BYPASS_THRESHOLD - 1,
            "cancel_timeout must not advance forced unavailable bypass counter"
        );
        assert!(
            tel_rx.try_recv().is_err(),
            "cancel_timeout must not emit a failed/bypassed migration outcome"
        );
        let retry = app
            .oidc_migration
            .retry_message
            .as_deref()
            .expect("retryable cancel_timeout message shown on prompt");
        assert!(retry.contains("too long to cancel"), "{retry}");
        assert!(retry.contains("Enter to retry"), "{retry}");
        let rendered = render_bottom(&mut app, ui::oidc_migration::draw, 100, 14);
        assert!(rendered.contains("too long to cancel"), "{rendered}");

        // A late OidcCompleted arriving on generation 4 still reconciles from Phase::Prompt.
        oidc_migration::apply_event(
            &mut app,
            &client,
            MigrationEvent {
                generation: 4,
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
        let done_ev = tel_rx.try_recv().expect("late completion emits outcome");
        assert_eq!(done_ev.name, telemetry::event::OIDC_MIGRATION_OUTCOME);
        assert_eq!(done_ev.properties.get("outcome"), Some(&json!("completed")));
    }
}

#[test]
fn wizard_late_oidc_completed_recovers_from_error_and_ignores_subsequent_failures() {
    use vibe_rs::server::CliAuthMechanism;
    use vibe_rs::setup::wizard::{BrowserSignInState, SignInVariant};

    let mut state = BrowserSignInState::default();
    apply_sign_in_event(
        &mut state,
        SignInEvent::Failed {
            message: "Previous sign-in took too long to cancel. Please try again.".into(),
            error_type: Some("client_error".into()),
            error_reason: Some("cancel_timeout".into()),
        },
    );
    assert_eq!(state.variant, SignInVariant::Error);
    assert!(state.finished.is_none());

    apply_sign_in_event(
        &mut state,
        SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
            stored_api_key_removal: None,
            shell_api_key_preserved: false,
            storage_notice: None,
        },
    );
    assert_eq!(state.variant, SignInVariant::Success);
    assert!(state.finished.is_some());

    // Once completed, an overlapping retry failure cannot clobber the armed completion.
    apply_sign_in_event(
        &mut state,
        SignInEvent::Failed {
            message: "late overlapping failure".into(),
            error_type: Some("client_error".into()),
            error_reason: Some("rpc_error".into()),
        },
    );
    assert_eq!(state.variant, SignInVariant::Success);
    assert!(state.finished.is_some());
}

#[test]
fn wizard_ignores_late_oidc_completed_after_dwell_and_on_tenant_selection() {
    use vibe_rs::server::CliAuthMechanism;
    use vibe_rs::setup::auth::oidc::OidcTenantOption;
    use vibe_rs::setup::auth::tenant_picker::TenantPicker;

    let mut wizard = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    let late_completed = || SignInEvent::OidcCompleted {
        cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
        stored_api_key_removal: None,
        shell_api_key_preserved: false,
        storage_notice: None,
    };

    assert!(apply_wizard_sign_in_event(&mut wizard, late_completed()));
    assert!(wizard.browser_sign_in.completed);
    assert!(wizard.browser_sign_in.finished.is_some());

    // Simulate the 2s dwell firing and consuming `finished`, then landing on TenantSelection.
    let _ = wizard.browser_sign_in.finished.take().expect("dwell armed");
    wizard.tenant_picker = TenantPicker::new(
        vec![
            OidcTenantOption {
                organization_id: "org-1".into(),
                organization_name: "Alpha".into(),
                workspace_id: "ws-1".into(),
                workspace_name: "Main".into(),
            },
            OidcTenantOption {
                organization_id: "org-2".into(),
                organization_name: "Beta".into(),
                workspace_id: "ws-2".into(),
                workspace_name: "Dev".into(),
            },
        ],
        None,
        None,
    );
    wizard.tenant_picker.org_list.select(1);
    wizard.screen = Screen::TenantSelection;

    // Even direct `apply_sign_in_event` ignores a second OidcCompleted once `completed` is set.
    apply_sign_in_event(&mut wizard.browser_sign_in, late_completed());
    assert!(wizard.browser_sign_in.finished.is_none());

    // Off `Screen::BrowserSignIn`, `apply_wizard_sign_in_event` ignores all sign-in events.
    assert!(!apply_wizard_sign_in_event(&mut wizard, late_completed()));
    assert_eq!(wizard.screen, Screen::TenantSelection);
    assert_eq!(wizard.tenant_picker.org_list.selected(), 1);
    assert!(wizard.browser_sign_in.finished.is_none());
}

#[tokio::test]
async fn recovery_cancel_timeout_keeps_retryable_prompt_preserves_cancel_and_allows_retry() {
    use vibe_rs::server::CliAuthMechanism;
    use vibe_rs::setup::auth::oidc::{self, CANCEL_TIMEOUT_REASON};

    for reason in [RecoveryReason::StoredApiKey, RecoveryReason::ExpiredSignIn] {
        let client = Arc::new(Client::stub());
        client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
        let mut app = App::default();
        let (ev_tx, _ev_rx) = tokio::sync::mpsc::channel(16);
        let (tel_tx, mut tel_rx) = tokio::sync::mpsc::channel(16);
        app.events = Some(ev_tx.clone());
        app.telemetry_tx = Some(tel_tx);
        app.oidc_recovery.open = true;
        app.oidc_recovery.reason = reason;
        app.oidc_recovery.generation = 4;
        app.oidc_recovery.cancel = Some(oidc::spawn_recovery(client.clone(), ev_tx, 4));
        app.oidc_recovery.phase = RecoveryPhase::SigningIn(RecoverySignInView {
            is_device_flow: true,
            status: "Starting device sign-in...".into(),
            ..Default::default()
        });

        oidc_recovery::apply_event(
            &mut app,
            &client,
            RecoveryEvent {
                generation: 4,
                event: SignInEvent::Failed {
                    message: "Previous sign-in took too long to cancel. Please try again.".into(),
                    error_type: Some("client_error".into()),
                    error_reason: Some(CANCEL_TIMEOUT_REASON.into()),
                },
            },
        );

        assert!(app.oidc_recovery.open, "reason={reason:?} must stay open");
        assert!(matches!(app.oidc_recovery.phase, RecoveryPhase::Prompt));
        assert_eq!(app.oidc_recovery.generation, 4);
        assert!(
            app.oidc_recovery.cancel.is_some(),
            "cancel_timeout must preserve cancel handle so retry redirects LateSink"
        );
        assert_eq!(app.oidc_recovery.list.selected(), 0);
        assert!(app.oidc_recovery.opened_at.is_none());
        assert_eq!(app.view.transcript.revision(), 0);
        assert!(
            tel_rx.try_recv().is_err(),
            "cancel_timeout must not emit a failed recovery outcome"
        );
        let retry = app
            .oidc_recovery
            .retry_message
            .as_deref()
            .expect("retryable cancel_timeout message shown on prompt");
        assert!(retry.contains("too long to cancel"), "{retry}");
        assert!(
            retry.contains("Press Enter to retry, or Esc to dismiss."),
            "{retry}"
        );
        let rendered = render_bottom(&mut app, ui::oidc_recovery::draw, 100, 14);
        assert!(rendered.contains("too long to cancel"), "{rendered}");

        // Pressing Enter immediately retries (hands off preserved cancel and increments generation).
        oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Enter));
        assert!(app.oidc_recovery.open);
        assert!(matches!(
            app.oidc_recovery.phase,
            RecoveryPhase::SigningIn(_)
        ));
        assert_eq!(app.oidc_recovery.generation, 5);
        assert!(app.oidc_recovery.retry_message.is_none());
        assert!(app.oidc_recovery.cancel.is_some());
        assert!(tel_rx.try_recv().is_err());

        // Late OidcCompleted arriving while on the retryable Prompt still reconciles cleanly.
        app.oidc_recovery.phase = RecoveryPhase::Prompt;
        oidc_recovery::apply_event(
            &mut app,
            &client,
            RecoveryEvent {
                generation: 5,
                event: SignInEvent::OidcCompleted {
                    cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                    stored_api_key_removal: None,
                    shell_api_key_preserved: false,
                    storage_notice: None,
                },
            },
        );
        assert!(!app.oidc_recovery.open);
        assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));
        let done_ev = tel_rx.try_recv().expect("late completion emits outcome");
        assert_eq!(done_ev.name, telemetry::event::OIDC_RECOVERY_OUTCOME);
        assert_eq!(done_ev.properties.get("outcome"), Some(&json!("completed")));
    }
}

#[tokio::test]
async fn recovery_cancel_timeout_then_non_retry_exit_ignores_late_oidc_completed() {
    use vibe_rs::server::CliAuthMechanism;
    use vibe_rs::setup::auth::oidc::{self, CANCEL_TIMEOUT_REASON};

    let setup_after_cancel_timeout = || {
        let client = Arc::new(Client::stub());
        client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
        let mut app = App::default();
        let (ev_tx, _ev_rx) = tokio::sync::mpsc::channel(16);
        let (tel_tx, tel_rx) = tokio::sync::mpsc::channel(16);
        app.events = Some(ev_tx.clone());
        app.telemetry_tx = Some(tel_tx);
        app.oidc_recovery.open = true;
        app.oidc_recovery.reason = RecoveryReason::StoredApiKey;
        app.oidc_recovery.generation = 4;
        app.oidc_recovery.cancel = Some(oidc::spawn_recovery(client.clone(), ev_tx, 4));
        app.oidc_recovery.phase = RecoveryPhase::SigningIn(RecoverySignInView {
            is_device_flow: true,
            status: "Starting device sign-in...".into(),
            ..Default::default()
        });
        oidc_recovery::apply_event(
            &mut app,
            &client,
            RecoveryEvent {
                generation: 4,
                event: SignInEvent::Failed {
                    message: "Previous sign-in took too long to cancel. Please try again.".into(),
                    error_type: Some("client_error".into()),
                    error_reason: Some(CANCEL_TIMEOUT_REASON.into()),
                },
            },
        );
        assert!(app.oidc_recovery.open);
        assert!(matches!(app.oidc_recovery.phase, RecoveryPhase::Prompt));
        assert_eq!(app.oidc_recovery.generation, 4);
        assert!(app.oidc_recovery.cancel.is_some());
        (app, client, tel_rx)
    };

    let late_completed = || RecoveryEvent {
        generation: 4,
        event: SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
            stored_api_key_removal: None,
            shell_api_key_preserved: false,
            storage_notice: None,
        },
    };

    // Choosing "Enter a new API key" invalidates generation 4 and drops cancel.
    let (mut app, client, mut tel_rx) = setup_after_cancel_timeout();
    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Down));
    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Enter));
    assert!(!app.oidc_recovery.open);
    assert!(app.oidc_recovery.cancel.is_none());
    assert_eq!(app.oidc_recovery.generation, 5);
    assert!(app.provider_key.open);
    assert_eq!(app.provider_key.provider, "mistral");
    let ev = tel_rx.try_recv().expect("entered_api_key outcome emitted");
    assert_eq!(ev.name, telemetry::event::OIDC_RECOVERY_OUTCOME);
    assert_eq!(
        ev.properties.get("outcome"),
        Some(&json!("entered_api_key"))
    );
    while tel_rx.try_recv().is_ok() {}

    oidc_recovery::apply_event(&mut app, &client, late_completed());
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert!(app.provider_key.open);
    assert_eq!(app.view.transcript.revision(), 0);
    assert!(app.overlays.notice.is_none());
    assert!(
        tel_rx.try_recv().is_err(),
        "late OidcCompleted on old generation must not emit completed after enter_api_key"
    );

    // Dismissing the retryable prompt with Esc also invalidates generation 4 and drops cancel.
    let (mut app, client, mut tel_rx) = setup_after_cancel_timeout();
    oidc_recovery::handle_key(&mut app, &client, key(KeyCode::Esc));
    assert!(!app.oidc_recovery.open);
    assert!(app.oidc_recovery.cancel.is_none());
    assert_eq!(app.oidc_recovery.generation, 5);
    let ev = tel_rx.try_recv().expect("dismissed outcome emitted");
    assert_eq!(ev.name, telemetry::event::OIDC_RECOVERY_OUTCOME);
    assert_eq!(ev.properties.get("outcome"), Some(&json!("dismissed")));

    oidc_recovery::apply_event(&mut app, &client, late_completed());
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert_eq!(app.view.transcript.revision(), 0);
    assert!(app.overlays.notice.is_none());
    assert!(
        tel_rx.try_recv().is_err(),
        "late OidcCompleted on old generation must not emit completed after dismiss"
    );
}
