//! OIDC opt-in, wire contracts, and credential-free completion.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::Terminal;
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::setup::auth::oidc::{OidcPoll, OidcStart, OidcStatus};
use vibe_rs::setup::auth::rpc::{OidcFlow, SetupStatus};
use vibe_rs::setup::auth::sign_in_flow::{SignInEvent, SignInStatus};
use vibe_rs::setup::wizard::context::OnboardingContext;
use vibe_rs::setup::wizard::paint;
use vibe_rs::setup::wizard::sign_in::{apply_sign_in_event, SUCCESS_DWELL};
use vibe_rs::setup::wizard::{
    screens, submit, Action, BrowserSignInState, OnboardingState, Screen, SignInVariant,
};

#[test]
fn oidc_start_returns_only_identity_and_poll_accepts_optional_fields() {
    // Producer: app_server/_setup_oidc.py OidcStartResponse and OidcPollResponse.
    let start: OidcStart = serde_json::from_value(json!({"attemptId": "attempt"})).unwrap();
    assert_eq!(start.attempt_id, "attempt");
    for frame in [
        json!({"status": "waiting"}),
        json!({"status": "waiting", "authorizationUrl": null, "detail": null}),
    ] {
        let poll: OidcPoll = serde_json::from_value(frame).unwrap();
        assert_eq!(poll.status, OidcStatus::Waiting);
        assert!(poll.authorization_url.is_none());
        assert!(poll.detail.is_none());
    }
    for (tag, status) in [
        ("waiting", OidcStatus::Waiting),
        ("exchanging", OidcStatus::Exchanging),
        ("completed", OidcStatus::Completed),
        ("failed", OidcStatus::Failed),
    ] {
        let poll: OidcPoll = serde_json::from_value(json!({"status": tag,
            "authorizationUrl": "https://auth.mistral.ai/authorize", "detail": "detail"}))
        .unwrap();
        assert_eq!(poll.status, status);
        assert_eq!(
            poll.authorization_url.as_deref(),
            Some("https://auth.mistral.ai/authorize")
        );
        assert_eq!(poll.detail.as_deref(), Some("detail"));
        assert!(poll.cli_auth_mechanism.is_none());
    }
    let completed: OidcPoll = serde_json::from_value(json!({
        "status": "completed",
        "authorizationUrl": "https://auth.mistral.ai/authorize",
        "cliAuthMechanism": "oidc",
    }))
    .unwrap();
    assert_eq!(completed.cli_auth_mechanism.as_deref(), Some("oidc"));
}

#[test]
fn non_browser_provider_auth_routing_respects_oidc_flag() {
    for enabled in [false, true] {
        let mut state = OnboardingState::default();
        state.context.supports_browser_sign_in = false;
        state.context.oidc_enabled = enabled;
        state.context.provider.name = "example-gateway".into();
        state.context.provider.browser_auth_base_url = None;
        state.context.provider.browser_auth_api_base_url = None;
        state.config = state.context.clone();
        state.screen = Screen::ThemeSelection;
        let key = |code| KeyEvent::new(code, KeyModifiers::NONE);
        assert!(matches!(
            screens::handle_key(&mut state, key(KeyCode::Enter)),
            Some(Action::SelectTheme(_))
        ));
        assert_eq!(
            state.screen,
            if enabled {
                Screen::AuthMethod
            } else {
                Screen::ApiKey
            }
        );
        if enabled {
            state.auth_method_selected = 1;
            assert!(matches!(
                screens::handle_key(&mut state, key(KeyCode::Enter)),
                Some(Action::AbortSignIn)
            ));
            assert_eq!(state.context.provider, state.config.provider);
        }
        screens::handle_key(&mut state, key(KeyCode::Esc));
        assert_eq!(
            state.screen,
            if enabled {
                Screen::AuthMethod
            } else {
                Screen::ThemeSelection
            }
        );
        if enabled {
            state.auth_method_selected = 0;
            screens::handle_key(&mut state, key(KeyCode::Enter));
            assert_eq!(state.screen, Screen::SignInTarget);
            assert!(matches!(
                screens::handle_key(&mut state, key(KeyCode::Enter)),
                Some(Action::StartBrowserSignIn)
            ));
            assert!(state.context.uses_oidc(true));
            assert_eq!(state.context, state.config);
        }
    }
}

#[test]
fn oidc_mistral_target_does_not_warn_about_config_it_will_preserve() {
    let mut state = OnboardingState::default();
    state.context.oidc_enabled = true;
    state.context.provider.browser_auth_base_url = Some("https://console.custom.invalid".into());
    state.config = state.context.clone();
    state.screen = Screen::SignInTarget;
    assert!(matches!(
        screens::handle_key(
            &mut state,
            KeyEvent::new(KeyCode::Enter, KeyModifiers::NONE)
        ),
        Some(Action::StartBrowserSignIn)
    ));
    assert!(!state.override_confirm_armed);
    assert!(state.context.uses_oidc(true));
    assert_eq!(state.context, state.config);
}

#[test]
fn oidc_preserves_inference_config_through_retry_and_manual_entry() {
    for browser_base in [None, Some("https://console.custom.invalid")] {
        let mut state = OnboardingState::default();
        state.context.oidc_enabled = true;
        state.context.provider.name = "custom-gateway".into();
        state.context.provider.api_base = "https://gateway.invalid/v1".into();
        state.context.provider.api_key_env_var = "GATEWAY_API_KEY".into();
        state.context.provider.browser_auth_base_url = browser_base.map(str::to_owned);
        state.context.provider.browser_auth_api_base_url =
            browser_base.map(|base| format!("{base}/api"));
        state.context.console_base_url = "https://console.gateway.invalid".into();
        state.context.vibe_base_url = "https://chat.gateway.invalid".into();
        state.config = state.context.clone();
        state.screen = Screen::SignInTarget;
        let expected = serde_json::to_value(submit::choices(&state)).unwrap();
        let key = |code| KeyEvent::new(code, KeyModifiers::NONE);
        assert!(matches!(
            screens::handle_key(&mut state, key(KeyCode::Enter)),
            Some(Action::StartBrowserSignIn)
        ));
        assert_eq!(state.context, state.config);
        apply_sign_in_event(
            &mut state.browser_sign_in,
            SignInEvent::Failed {
                message: "Sign-in failed.".into(),
                error_type: None,
                error_reason: None,
            },
        );
        assert!(matches!(
            screens::handle_key(&mut state, key(KeyCode::Char('r'))),
            Some(Action::RetrySignIn)
        ));
        assert!(state.context.uses_oidc(true));
        assert_eq!(state.context, state.config);
        assert!(matches!(
            screens::handle_key(&mut state, key(KeyCode::Char('m'))),
            Some(Action::AbortSignIn)
        ));
        assert_eq!(state.screen, Screen::ApiKey);
        screens::paste(&mut state, "synthetic-gateway-key");
        assert!(matches!(
            screens::handle_key(&mut state, key(KeyCode::Enter)),
            Some(Action::SubmitApiKey(_))
        ));
        assert_eq!(state.context, state.config);
        assert_eq!(
            serde_json::to_value(submit::choices(&state)).unwrap(),
            expected
        );
    }
}

#[test]
fn oidc_flag_defaults_false_and_is_omitted_for_legacy_status() {
    let frame = super::fixture()["statusResponse"].clone();
    let status: SetupStatus = serde_json::from_value(frame).unwrap();
    assert!(!status.oidc_enabled);
    assert_eq!(status.oidc_flow, None);
    assert_eq!(status.allow_mistral_api_key_setup, None);
    assert_eq!(status.provider.allow_mistral_api_key_setup, None);
    let ctx = OnboardingContext::from_status(&status);
    assert_eq!(ctx.provider.allow_mistral_api_key_setup, None);
    assert_eq!(ctx.oidc_flow, None);
    assert!(!ctx.uses_oidc_device_flow());
    let serialized = serde_json::to_value(status).unwrap();
    assert!(serialized.get("oidcEnabled").is_none());
    assert!(serialized.get("oidcFlow").is_none());
    assert!(serialized.get("allowMistralApiKeySetup").is_none());
    assert!(serialized["provider"]
        .get("allowMistralApiKeySetup")
        .is_none());
}

#[test]
fn oidc_flow_round_trips_tolerates_unknown_and_gates_device_copy() {
    let mut frame = super::fixture()["statusResponse"].clone();
    frame["oidcEnabled"] = json!(true);
    frame["oidcFlow"] = json!("device");
    let device_status: SetupStatus = serde_json::from_value(frame.clone()).unwrap();
    assert_eq!(device_status.oidc_flow, Some(OidcFlow::Device));
    assert_eq!(
        serde_json::to_value(&device_status).unwrap()["oidcFlow"],
        "device"
    );
    let device_ctx = OnboardingContext::from_status(&device_status);
    assert_eq!(device_ctx.oidc_flow, Some(OidcFlow::Device));
    assert!(device_ctx.uses_oidc_device_flow());

    // A pinned console never runs OIDC, so device copy stays off even if oidcFlow=device.
    let mut pinned = device_ctx.clone();
    pinned.pinned_console_url = Some("https://console.acme.internal".into());
    assert!(!pinned.uses_oidc_device_flow());

    // Browser flow keeps browser copy.
    frame["oidcFlow"] = json!("browser");
    let browser_status: SetupStatus = serde_json::from_value(frame.clone()).unwrap();
    let browser_ctx = OnboardingContext::from_status(&browser_status);
    assert_eq!(browser_ctx.oidc_flow, Some(OidcFlow::Browser));
    assert!(!browser_ctx.uses_oidc_device_flow());

    // ADR 0014: an unknown future oidcFlow value deserializes cleanly and falls back to browser copy.
    frame["oidcFlow"] = json!("future_flow");
    let unknown_status: SetupStatus = serde_json::from_value(frame).unwrap();
    assert_eq!(unknown_status.oidc_flow, Some(OidcFlow::Unknown));
    let unknown_ctx = OnboardingContext::from_status(&unknown_status);
    assert_eq!(unknown_ctx.oidc_flow, Some(OidcFlow::Unknown));
    assert!(!unknown_ctx.uses_oidc_device_flow());
}

fn render_wizard_text(wizard: &mut OnboardingState) -> String {
    let mut app = App::default();
    let (width, height) = (80, 28);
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

#[test]
fn onboarding_renders_device_flow_copy_only_when_device_flow_is_active() {
    for screen in [Screen::AuthMethod, Screen::SignInTarget] {
        let mut device = OnboardingState {
            open: true,
            screen,
            ..OnboardingState::default()
        };
        device.context.oidc_enabled = true;
        device.context.oidc_flow = Some(OidcFlow::Device);
        let text = render_wizard_text(&mut device);
        assert!(!text.contains("Launch browser"), "{text}");
        if screen == Screen::AuthMethod {
            assert!(text.contains("Sign in with a device code"), "{text}");
            assert!(
                text.contains("Open a link in any browser to sign in and finish setup."),
                "{text}"
            );
        } else {
            assert!(text.contains("Where do you sign in?"), "{text}");
            assert!(
                text.contains("Sign in to Mistral AI Studio with a code in any browser."),
                "{text}"
            );
            assert!(!text.contains("Sign in with a device code"), "{text}");
        }

        for (oidc_enabled, flow, pinned) in [
            (false, Some(OidcFlow::Device), None),
            (true, Some(OidcFlow::Browser), None),
            (true, Some(OidcFlow::Unknown), None),
            (true, None, None),
            (
                true,
                Some(OidcFlow::Device),
                Some("https://console.acme.internal"),
            ),
        ] {
            let mut browser = OnboardingState {
                open: true,
                screen,
                ..OnboardingState::default()
            };
            browser.context.oidc_enabled = oidc_enabled;
            browser.context.oidc_flow = flow;
            browser.context.pinned_console_url = pinned.map(str::to_owned);
            let text = render_wizard_text(&mut browser);
            assert!(text.contains("Launch browser"), "{text}");
            assert!(!text.contains("Sign in with a device code"), "{text}");
            assert!(!text.contains("with a code in any browser"), "{text}");
        }
    }
}

#[test]
fn oidc_enabled_round_trips_and_seeds_context() {
    let mut frame = super::fixture()["statusResponse"].clone();
    frame["oidcEnabled"] = json!(true);
    // Older servers omit per-provider `allowMistralApiKeySetup`: leave it
    // `None` so non-Mistral or pinned-console providers are never falsely
    // blocked client-side (the server remains authoritative on store).
    let legacy_status: SetupStatus = serde_json::from_value(frame.clone()).unwrap();
    let legacy_ctx = OnboardingContext::from_status(&legacy_status);
    assert!(legacy_ctx.oidc_enabled);
    assert_eq!(legacy_ctx.provider.allow_mistral_api_key_setup, None);
    assert_eq!(
        serde_json::to_value(legacy_status).unwrap()["oidcEnabled"],
        true
    );

    // Top-level `allowMistralApiKeySetup` alone is preserved on `SetupStatus`
    // for wire compatibility without overriding a provider that omitted it.
    frame["allowMistralApiKeySetup"] = json!(false);
    let top_level_only: SetupStatus = serde_json::from_value(frame.clone()).unwrap();
    assert_eq!(top_level_only.allow_mistral_api_key_setup, Some(false));
    assert_eq!(
        OnboardingContext::from_status(&top_level_only)
            .provider
            .allow_mistral_api_key_setup,
        None
    );
    assert_eq!(
        serde_json::to_value(top_level_only).unwrap()["allowMistralApiKeySetup"],
        false
    );

    // Per-provider `allowMistralApiKeySetup` seeds the provider view directly
    // and is omitted when submitting choices back to the server.
    frame["provider"]["allowMistralApiKeySetup"] = json!(true);
    let per_provider_status: SetupStatus = serde_json::from_value(frame.clone()).unwrap();
    let per_provider_ctx = OnboardingContext::from_status(&per_provider_status);
    assert_eq!(
        per_provider_ctx.provider.allow_mistral_api_key_setup,
        Some(true)
    );
    let mut state = OnboardingState::default();
    vibe_rs::setup::wizard::seed(&mut state, &per_provider_status);
    let submitted = serde_json::to_value(submit::choices(&state)).unwrap();
    assert!(submitted["provider"]
        .get("allowMistralApiKeySetup")
        .is_none());

    // Server explicitly blocking API-key setup on the provider view.
    frame["provider"]["allowMistralApiKeySetup"] = json!(false);
    let blocked_status: SetupStatus = serde_json::from_value(frame).unwrap();
    assert_eq!(
        OnboardingContext::from_status(&blocked_status)
            .provider
            .allow_mistral_api_key_setup,
        Some(false)
    );
}

#[test]
fn oidc_completed_submits_choices_after_the_success_dwell() {
    let mut state = BrowserSignInState::default();
    apply_sign_in_event(
        &mut state,
        SignInEvent::StatusChanged(SignInStatus::Completed),
    );
    assert_eq!(state.variant, SignInVariant::Success);
    assert_eq!(state.message, "Sign-in complete");
    assert!(state.finished.is_none());
    let before = vibe_rs::clock::now();
    apply_sign_in_event(
        &mut state,
        SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(vibe_rs::server::CliAuthMechanism::Oidc),
            stored_api_key_removal: None,
            shell_api_key_preserved: false,
            storage_notice: None,
        },
    );
    let (at, action) = state.finished.as_ref().expect("armed");
    assert!(matches!(
        action,
        Action::CompleteOidc(Some(vibe_rs::server::CliAuthMechanism::Oidc), None)
    ));
    assert!(*at >= before + SUCCESS_DWELL);
}

#[test]
fn oidc_discards_abandoned_custom_domain_after_manual_entry() {
    let mut state = OnboardingState::default();
    state.context.oidc_enabled = true;
    state.config = state.context.clone();
    let expected = serde_json::to_value(submit::choices(&state)).unwrap();
    state.screen = Screen::SignInTarget;
    let key = |code| KeyEvent::new(code, KeyModifiers::NONE);
    screens::handle_key(&mut state, key(KeyCode::Down));
    screens::handle_key(&mut state, key(KeyCode::Enter));
    screens::paste(&mut state, "https://abandoned.example");
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Enter)),
        Some(Action::StartBrowserSignIn)
    ));
    assert_ne!(state.context, state.config);
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Char('m'))),
        Some(Action::AbortSignIn)
    ));
    screens::handle_key(&mut state, key(KeyCode::Esc));
    screens::handle_key(&mut state, key(KeyCode::Enter));
    // Back on the target screen, Mistral AI is preselected again.
    assert_eq!(state.sign_in_target_selected, 0);
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Enter)),
        Some(Action::StartBrowserSignIn)
    ));
    assert!(state.context.uses_oidc(state.sign_in_target_selected == 0));
    assert_eq!(state.context, state.config);
    assert_eq!(
        serde_json::to_value(submit::choices(&state)).unwrap(),
        expected
    );
}

#[test]
fn oidc_requires_explicit_mistral_target_without_a_pin() {
    // setup/status flag: app_server/_setup.py; target eligibility is the client choice.
    let mut context = OnboardingContext::default();
    assert!(!context.uses_oidc(true));
    context.oidc_enabled = true;
    assert!(context.uses_oidc(true));
    assert!(!context.uses_oidc(false));
    context.pinned_console_url = Some("https://console.mistral.ai".into());
    assert!(!context.uses_oidc(true));
    context.pinned_console_url = None;
    context.provider.name = "custom".into();
    assert!(context.uses_oidc(true));
    context.provider.name = "mistral".into();
    context.provider.browser_auth_base_url = Some("https://console.acme.internal".into());
    assert!(context.uses_oidc(true));
    context.provider.browser_auth_base_url = None;
    assert!(context.uses_oidc(true));
}

#[test]
fn oidc_device_flow_wire_and_state_folding() {
    // Producer: app_server/_setup_oidc.py OidcStartResponse and OidcPollResponse.
    let start: OidcStart =
        serde_json::from_value(json!({"attemptId": "dev-1", "flow": "device"})).unwrap();
    assert_eq!(start.attempt_id, "dev-1");
    assert_eq!(start.flow.as_deref(), Some("device"));

    let poll: OidcPoll = serde_json::from_value(json!({
        "status": "waiting",
        "authorizationUrl": null,
        "detail": null,
        "verificationUri": "https://auth.mistral.ai/device",
        "verificationUriComplete": "https://auth.mistral.ai/device?user_code=WDJB-MJHT",
        "userCode": "WDJB-MJHT",
        "expiresIn": 600,
    }))
    .unwrap();
    assert_eq!(poll.status, OidcStatus::Waiting);
    assert_eq!(
        poll.verification_uri.as_deref(),
        Some("https://auth.mistral.ai/device")
    );
    assert_eq!(
        poll.verification_uri_complete.as_deref(),
        Some("https://auth.mistral.ai/device?user_code=WDJB-MJHT")
    );
    assert_eq!(poll.user_code.as_deref(), Some("WDJB-MJHT"));
    assert_eq!(poll.expires_in, Some(600));

    // DeviceFlowStarted immediately switches to device chrome before any poll arrives.
    let mut state = BrowserSignInState::default();
    assert!(!state.device_flow);
    apply_sign_in_event(&mut state, SignInEvent::DeviceFlowStarted);
    assert!(state.device_flow);
    assert!(state.device_code.is_none());

    // Early failure before DeviceCodeReady stays in device chrome without a code.
    apply_sign_in_event(
        &mut state,
        SignInEvent::Failed {
            message: "OIDC issuer does not support the device authorization flow".into(),
            error_type: None,
            error_reason: None,
        },
    );
    assert!(state.device_flow);
    assert!(state.device_code.is_none());
    assert_eq!(state.variant, SignInVariant::Error);

    apply_sign_in_event(
        &mut state,
        SignInEvent::DeviceCodeReady {
            verification_uri: "https://auth.mistral.ai/device".into(),
            verification_uri_complete: Some(
                "https://auth.mistral.ai/device?user_code=WDJB-MJHT".into(),
            ),
            user_code: "WDJB-MJHT".into(),
            fallback_reason: None,
        },
    );
    assert!(state.device_flow);
    assert_eq!(
        state.sign_in_url.as_deref(),
        Some("https://auth.mistral.ai/device?user_code=WDJB-MJHT")
    );
    let device = state.device_code.as_ref().expect("device code populated");
    assert_eq!(device.verification_uri, "https://auth.mistral.ai/device");
    assert_eq!(device.user_code, "WDJB-MJHT");

    // Without verification_uri_complete, copy URL falls back to verification_uri.
    apply_sign_in_event(
        &mut state,
        SignInEvent::DeviceCodeReady {
            verification_uri: "https://auth.mistral.ai/device".into(),
            verification_uri_complete: None,
            user_code: "ABCD-1234".into(),
            fallback_reason: None,
        },
    );
    assert_eq!(
        state.sign_in_url.as_deref(),
        Some("https://auth.mistral.ai/device")
    );
    assert!(state
        .device_code
        .as_ref()
        .unwrap()
        .verification_uri_complete
        .is_none());

    // Error keeps device_code visible so user can retry or switch to API key.
    apply_sign_in_event(
        &mut state,
        SignInEvent::Failed {
            message: "OIDC device code expired; retry sign-in".into(),
            error_type: None,
            error_reason: None,
        },
    );
    assert_eq!(state.variant, SignInVariant::Error);
    assert!(state.device_code.is_some());

    // Auto-mode fallback from device flow to browser resets device_flow and device_code.
    let mut fallback_state = BrowserSignInState::default();
    apply_sign_in_event(&mut fallback_state, SignInEvent::DeviceFlowStarted);
    assert!(fallback_state.device_flow);
    apply_sign_in_event(
        &mut fallback_state,
        SignInEvent::Started {
            sign_in_url: "https://auth.mistral.ai/authorize".into(),
        },
    );
    assert!(!fallback_state.device_flow);
    assert!(fallback_state.device_code.is_none());
    assert_eq!(
        fallback_state.sign_in_url.as_deref(),
        Some("https://auth.mistral.ai/authorize")
    );
}

#[test]
fn provider_choice_third_party_api_key_esc_returns_to_provider_choice_under_oidc() {
    let mut frame = super::fixture()["statusResponse"].clone();
    frame["oidcEnabled"] = json!(true);
    frame["supportsBrowserSignIn"] = json!(false);
    frame["provider"]["name"] = json!("openai");
    frame["provider"]["apiKeyEnvVar"] = json!("OPENAI_API_KEY");
    frame["provider"]["browserAuthBaseUrl"] = serde_json::Value::Null;
    frame["provider"]["browserAuthApiBaseUrl"] = serde_json::Value::Null;
    frame["mistralProvider"] = super::fixture()["statusResponse"]["provider"].clone();
    let status: SetupStatus = serde_json::from_value(frame).unwrap();
    let mut state = OnboardingState {
        offers_provider_choice: true,
        screen: Screen::ProviderChoice,
        ..Default::default()
    };
    vibe_rs::setup::wizard::seed(&mut state, &status);
    state.screen = Screen::ProviderChoice;
    let key = |code| KeyEvent::new(code, KeyModifiers::NONE);
    // Select the third-party provider (index 1) -> lands on Screen::ApiKey.
    screens::handle_key(&mut state, key(KeyCode::Down));
    screens::handle_key(&mut state, key(KeyCode::Enter));
    assert_eq!(state.screen, Screen::ApiKey);
    // Pressing Esc returns to ProviderChoice, not AuthMethod.
    screens::handle_key(&mut state, key(KeyCode::Esc));
    assert_eq!(state.screen, Screen::ProviderChoice);
}

#[test]
fn esc_and_manual_keys_are_ignored_during_finishing_setup_until_failure() {
    let mut state = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    state.context.oidc_enabled = true;
    state.config = state.context.clone();
    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::Started {
            sign_in_url: "https://auth.mistral.ai/authorize?state=test".into(),
        },
    );
    state.browser_sign_in.show_url_help = true;
    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::StatusChanged(SignInStatus::Waiting),
    );
    assert!(!state.browser_sign_in.is_finishing());

    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::StatusChanged(SignInStatus::Exchanging),
    );
    assert!(state.browser_sign_in.is_finishing());

    let key = |code| KeyEvent::new(code, KeyModifiers::NONE);
    assert!(screens::handle_key(&mut state, key(KeyCode::Esc)).is_none());
    assert_eq!(state.screen, Screen::BrowserSignIn);
    assert!(screens::handle_key(&mut state, key(KeyCode::Char('m'))).is_none());
    assert_eq!(state.screen, Screen::BrowserSignIn);
    assert!(screens::handle_key(&mut state, key(KeyCode::Char('c'))).is_none());
    assert_eq!(state.screen, Screen::BrowserSignIn);
    assert!(matches!(
        screens::handle_key(
            &mut state,
            KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL)
        ),
        Some(Action::Cancel)
    ));

    let finishing_frame = render_wizard_text(&mut state);
    assert!(finishing_frame.contains("Finishing setup..."));
    assert!(finishing_frame.contains("Ctrl+C quit"));
    assert!(!finishing_frame.contains("Esc"));
    assert!(!finishing_frame.contains("copy this URL"));

    // If token exchange or storage fails during step 3, recovery keys unlock again.
    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::Failed {
            message: "Token exchange failed.".into(),
            error_type: None,
            error_reason: None,
        },
    );
    assert!(!state.browser_sign_in.is_finishing());
    let failed_frame = render_wizard_text(&mut state);
    assert!(failed_frame.contains("Token exchange failed."));
    assert!(failed_frame.contains("Esc"));
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Char('r'))),
        Some(Action::RetrySignIn)
    ));
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Esc)),
        Some(Action::AbortSignIn)
    ));
    assert_eq!(state.screen, Screen::SignInTarget);
}

#[test]
fn esc_is_ignored_during_device_finishing_and_success_dwell() {
    let key = |code| KeyEvent::new(code, KeyModifiers::NONE);
    let mut device = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    apply_sign_in_event(
        &mut device.browser_sign_in,
        SignInEvent::DeviceCodeReady {
            verification_uri: "https://auth.mistral.ai/device".into(),
            verification_uri_complete: None,
            user_code: "WDJB-MJHT".into(),
            fallback_reason: None,
        },
    );
    apply_sign_in_event(
        &mut device.browser_sign_in,
        SignInEvent::StatusChanged(SignInStatus::Exchanging),
    );
    assert!(device.browser_sign_in.is_finishing());
    assert!(screens::handle_key(&mut device, key(KeyCode::Esc)).is_none());
    assert!(screens::handle_key(&mut device, key(KeyCode::Char('m'))).is_none());
    assert!(screens::handle_key(&mut device, key(KeyCode::Char('c'))).is_none());
    assert_eq!(device.screen, Screen::BrowserSignIn);
    let frame = render_wizard_text(&mut device);
    assert!(frame.contains("Finishing setup..."));
    assert!(frame.contains("Ctrl+C quit"));
    assert!(!frame.contains("Press c to copy the link."));
    assert!(!frame.contains("Esc"));

    apply_sign_in_event(
        &mut device.browser_sign_in,
        SignInEvent::StatusChanged(SignInStatus::Completed),
    );
    apply_sign_in_event(
        &mut device.browser_sign_in,
        SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(vibe_rs::server::CliAuthMechanism::Oidc),
            stored_api_key_removal: None,
            shell_api_key_preserved: false,
            storage_notice: None,
        },
    );
    assert!(device.browser_sign_in.is_finishing());
    assert!(screens::handle_key(&mut device, key(KeyCode::Esc)).is_none());
    assert_eq!(device.screen, Screen::BrowserSignIn);
    let success_frame = render_wizard_text(&mut device);
    assert!(success_frame.contains("Sign-in complete"));
    assert!(success_frame.contains("Ctrl+C quit"));
    assert!(!success_frame.contains("Esc"));
}

#[test]
fn late_oidc_completed_after_failure_transitions_to_success_and_locks_retry() {
    let key = |code| KeyEvent::new(code, KeyModifiers::NONE);
    let mut state = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::Started {
            sign_in_url: "https://auth.mistral.ai/authorize?state=late".into(),
        },
    );
    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::Failed {
            message: "Browser sign-in expired.".into(),
            error_type: None,
            error_reason: None,
        },
    );
    assert_eq!(state.browser_sign_in.variant, SignInVariant::Error);
    assert!(matches!(
        screens::handle_key(&mut state, key(KeyCode::Char('r'))),
        Some(Action::RetrySignIn)
    ));

    // Late OidcCompleted without StatusChanged(Completed) (e.g. from bounded cancel-and-check).
    apply_sign_in_event(
        &mut state.browser_sign_in,
        SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(vibe_rs::server::CliAuthMechanism::Oidc),
            stored_api_key_removal: None,
            shell_api_key_preserved: false,
            storage_notice: None,
        },
    );
    assert_eq!(state.browser_sign_in.variant, SignInVariant::Success);
    assert_eq!(
        state.browser_sign_in.step,
        vibe_rs::setup::wizard::SignInStep::Finish
    );
    assert!(state.browser_sign_in.is_finishing());
    assert!(screens::handle_key(&mut state, key(KeyCode::Char('r'))).is_none());
    assert!(screens::handle_key(&mut state, key(KeyCode::Esc)).is_none());
    assert!(screens::handle_key(&mut state, key(KeyCode::Char('m'))).is_none());
    assert!(screens::handle_key(&mut state, key(KeyCode::Char('c'))).is_none());
    assert!(matches!(
        screens::handle_key(
            &mut state,
            KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL)
        ),
        Some(Action::Cancel)
    ));
    let frame = render_wizard_text(&mut state);
    assert!(frame.contains("Sign-in complete"));
    assert!(frame.contains("Ctrl+C quit"));
    assert!(!frame.contains("Esc"));
}

#[test]
fn shell_override_banner_clarifies_oidc_precedence_when_oidc_active() {
    let collapse = |s: &str| s.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut state = OnboardingState {
        open: true,
        screen: Screen::AuthMethod,
        ..Default::default()
    };
    state.context.oidc_enabled = true;
    state.context.shell_key_override = Some("MISTRAL_API_KEY".into());

    let auth_frame = collapse(&render_wizard_text(&mut state));
    assert!(
        auth_frame.contains("uses OIDC in Vibe without changing MISTRAL_API_KEY."),
        "{auth_frame}"
    );
    assert!(
        auth_frame.contains("If you choose \"Use an API key\", the shell value still overrides it"),
        "{auth_frame}"
    );

    state.screen = Screen::SignInTarget;
    let target_frame = collapse(&render_wizard_text(&mut state));
    assert!(
        target_frame.contains("uses OIDC in Vibe without changing MISTRAL_API_KEY."),
        "{target_frame}"
    );
    assert!(
        target_frame.contains("If you choose \"Other\", the shell value still overrides it"),
        "{target_frame}"
    );

    state.screen = Screen::ApiKey;
    let api_key_frame = collapse(&render_wizard_text(&mut state));
    assert!(
        api_key_frame.contains("overrides the key saved by setup"),
        "{api_key_frame}"
    );
}

#[test]
fn custom_domain_mistral_default_routes_to_oidc_unless_split_horizon() {
    let enter = KeyEvent::new(KeyCode::Enter, KeyModifiers::NONE);
    for domain in [
        "https://console.mistral.ai",
        "https://CONSOLE.MISTRAL.AI:443",
        "CONSOLE.MISTRAL.AI",
    ] {
        let mut state = OnboardingState {
            open: true,
            screen: Screen::CustomDomain,
            sign_in_target_selected: 1,
            ..Default::default()
        };
        state.context.oidc_enabled = true;
        state.custom_domain.value = domain.into();
        assert!(matches!(
            screens::handle_key(&mut state, enter),
            Some(Action::StartBrowserSignIn)
        ));
        assert_eq!(state.sign_in_target_selected, 0, "domain={domain}");
        assert!(
            state.context.uses_oidc(state.sign_in_target_selected == 0),
            "domain={domain}"
        );
        assert_eq!(
            state.context.provider.browser_auth_base_url.as_deref(),
            Some("https://console.mistral.ai"),
            "domain={domain}"
        );
    }

    let mut from_custom = OnboardingState {
        open: true,
        screen: Screen::CustomDomain,
        sign_in_target_selected: 1,
        ..Default::default()
    };
    from_custom.context.oidc_enabled = true;
    from_custom.context.provider.api_base = "https://api.acme.internal/v1".into();
    from_custom.context.provider.browser_auth_base_url =
        Some("https://console.acme.internal".into());
    from_custom.context.provider.browser_auth_api_base_url =
        Some("https://console.acme.internal/api".into());
    from_custom.context.vibe_base_url = "https://chat.acme.internal".into();
    from_custom.config = from_custom.context.clone();
    from_custom.custom_domain.value = "https://CONSOLE.MISTRAL.AI:443".into();
    assert!(matches!(
        screens::handle_key(&mut from_custom, enter),
        Some(Action::StartBrowserSignIn)
    ));
    assert_eq!(from_custom.sign_in_target_selected, 0);
    assert_eq!(
        from_custom.context.provider.api_base,
        "https://api.mistral.ai/v1"
    );
    assert_eq!(from_custom.context.vibe_base_url, "https://chat.mistral.ai");

    let mut split = OnboardingState {
        open: true,
        screen: Screen::CustomDomain,
        sign_in_target_selected: 1,
        ..Default::default()
    };
    split.context.oidc_enabled = true;
    split.custom_domain.value = "https://console.mistral.ai".into();
    split.custom_domain_api.value = "https://connector.internal/api".into();
    assert!(matches!(
        screens::handle_key(&mut split, enter),
        Some(Action::StartBrowserSignIn)
    ));
    assert_eq!(split.sign_in_target_selected, 1);
    assert!(!split.context.uses_oidc(split.sign_in_target_selected == 0));
}
