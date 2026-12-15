//! `--setup` with a non-Mistral active provider offers both its API key and the Mistral setup.

use vibe_rs::setup::auth::rpc::{ProviderView, SetupStatus};
use vibe_rs::setup::wizard::context::matches_launch_snapshot;
use vibe_rs::setup::wizard::{self, screens, Action, OnboardingState, Screen};

use super::onboarding_screens::keys::{down, enter, esc, type_into};
use super::onboarding_seed::status;

fn custom_status() -> SetupStatus {
    let mistral = status::default_status();
    SetupStatus {
        provider: ProviderView {
            name: "custom-provider".into(),
            api_base: "http://localhost:4000/v1".into(),
            api_key_env_var: "CUSTOM_API_KEY".into(),
            browser_auth_base_url: None,
            browser_auth_api_base_url: None,
            browser_auth_allow_origin_rewrite: false,
            allow_mistral_api_key_setup: None,
        },
        supports_browser_sign_in: false,
        mistral_provider: Some(mistral.provider.clone()),
        ..mistral
    }
}

fn seeded(offers_provider_choice: bool) -> OnboardingState {
    let mut state = OnboardingState {
        offers_provider_choice,
        ..OnboardingState::default()
    };
    wizard::seed(&mut state, &custom_status());
    state.screen = Screen::ThemeSelection;
    state
}

#[test]
fn setup_offers_the_provider_choice_after_the_theme() {
    let mut state = seeded(true);
    screens::handle_key(&mut state, enter());
    assert_eq!(state.screen, Screen::ProviderChoice);
}

#[test]
fn other_rounds_keep_the_active_provider_api_key_only() {
    let mut state = seeded(false);
    screens::handle_key(&mut state, enter());
    assert_eq!(state.screen, Screen::ApiKey);
    assert_eq!(state.context.provider.name, "custom-provider");
}

#[test]
fn choosing_mistral_opens_the_browser_sign_in_flow() {
    let mut state = seeded(true);
    state.screen = Screen::ProviderChoice;
    screens::handle_key(&mut state, enter());
    assert_eq!(state.screen, Screen::AuthMethod);
    assert_eq!(state.context.provider.name, "mistral");
    assert!(state.context.supports_browser_sign_in);
    assert_eq!(state.config.provider.name, "mistral");

    screens::handle_key(&mut state, enter());
    let action = screens::handle_key(&mut state, enter());
    assert!(matches!(action, Some(Action::StartBrowserSignIn)));
    assert_eq!(state.screen, Screen::BrowserSignIn);
}

#[test]
fn choosing_the_active_provider_asks_for_its_api_key() {
    let mut state = seeded(true);
    state.screen = Screen::ProviderChoice;
    screens::handle_key(&mut state, down());
    screens::handle_key(&mut state, enter());
    assert_eq!(state.screen, Screen::ApiKey);
    assert_eq!(state.context.provider.name, "custom-provider");
    assert!(!state.context.supports_browser_sign_in);
}

#[test]
fn esc_walks_back_to_the_provider_choice() {
    let mut state = seeded(true);
    state.screen = Screen::ProviderChoice;
    screens::handle_key(&mut state, enter());
    screens::handle_key(&mut state, esc());
    assert_eq!(state.screen, Screen::ProviderChoice);

    screens::handle_key(&mut state, down());
    screens::handle_key(&mut state, enter());
    screens::handle_key(&mut state, esc());
    assert_eq!(state.screen, Screen::ProviderChoice);

    screens::handle_key(&mut state, esc());
    assert_eq!(state.screen, Screen::ThemeSelection);
}

#[test]
fn a_key_typed_for_mistral_is_not_submitted_for_the_other_provider() {
    let mut state = seeded(true);
    state.screen = Screen::ProviderChoice;
    screens::handle_key(&mut state, enter());
    screens::handle_key(&mut state, down());
    screens::handle_key(&mut state, enter());
    assert_eq!(state.screen, Screen::ApiKey);
    type_into(&mut state, "mistral-secret");
    screens::handle_key(&mut state, esc());
    screens::handle_key(&mut state, esc());

    screens::handle_key(&mut state, down());
    screens::handle_key(&mut state, enter());
    assert_eq!(state.context.provider.name, "custom-provider");
    assert!(screens::handle_key(&mut state, enter()).is_none());
}

#[test]
fn choosing_mistral_on_a_configured_console_still_resolves_the_tenant() {
    let mut state = OnboardingState {
        offers_provider_choice: true,
        ..OnboardingState::default()
    };
    let status = SetupStatus {
        mistral_sign_in_urls_derived: true,
        ..custom_status()
    };
    wizard::seed(&mut state, &status);
    state.screen = Screen::ProviderChoice;
    screens::handle_key(&mut state, enter());
    assert_eq!(state.context.provider.name, "mistral");
    assert!(!matches_launch_snapshot(&state.context, &state.config));

    screens::handle_key(&mut state, esc());
    screens::handle_key(&mut state, down());
    screens::handle_key(&mut state, enter());
    assert_eq!(state.context.provider.name, "custom-provider");
    assert!(matches_launch_snapshot(&state.context, &state.config));
}

fn shell_key_status(active: Option<&str>, mistral: Option<&str>) -> SetupStatus {
    SetupStatus {
        active_credential_source: active.map(str::to_owned),
        mistral_active_credential_source: mistral.map(str::to_owned),
        ..custom_status()
    }
}

fn shell_key_seeded(active: Option<&str>, mistral: Option<&str>) -> OnboardingState {
    let mut state = OnboardingState {
        offers_provider_choice: true,
        ..OnboardingState::default()
    };
    wizard::seed(&mut state, &shell_key_status(active, mistral));
    state.screen = Screen::ProviderChoice;
    state
}

#[test]
fn choosing_mistral_warns_for_its_own_shell_key() {
    let mut state = shell_key_seeded(None, Some("process_env"));
    screens::handle_key(&mut state, enter());
    assert_eq!(state.screen, Screen::AuthMethod);
    assert_eq!(
        state.context.shell_key_override.as_deref(),
        Some("MISTRAL_API_KEY")
    );
}

#[test]
fn choosing_the_active_provider_warns_for_its_own_shell_key() {
    let mut state = shell_key_seeded(Some("process_env"), Some("process_env"));
    screens::handle_key(&mut state, down());
    screens::handle_key(&mut state, enter());
    assert_eq!(state.screen, Screen::ApiKey);
    assert_eq!(
        state.context.shell_key_override.as_deref(),
        Some("CUSTOM_API_KEY")
    );
}

#[test]
fn backing_out_of_mistral_restores_the_active_providers_warning() {
    for (case, mistral, mistral_warning) in [
        (
            "mistral shell key",
            Some("process_env"),
            Some("MISTRAL_API_KEY"),
        ),
        ("no mistral shell key", None, None),
    ] {
        let mut state = shell_key_seeded(Some("process_env"), mistral);
        screens::handle_key(&mut state, enter());
        let warning = state.context.shell_key_override.as_deref();
        assert_eq!(warning, mistral_warning, "{case}");
        screens::handle_key(&mut state, esc());
        screens::handle_key(&mut state, down());
        screens::handle_key(&mut state, enter());
        let warning = state.context.shell_key_override.as_deref();
        assert_eq!(warning, Some("CUSTOM_API_KEY"), "{case}");
    }
}

#[test]
fn choosing_mistral_on_a_configured_console_preselects_other() {
    let mut status = custom_status();
    if let Some(mistral) = status.mistral_provider.as_mut() {
        mistral.browser_auth_base_url = Some("https://console.acme.internal".into());
        mistral.browser_auth_api_base_url = Some("https://console.acme.internal/api".into());
    }
    let mut state = OnboardingState {
        offers_provider_choice: true,
        ..OnboardingState::default()
    };
    wizard::seed(&mut state, &status);
    state.screen = Screen::ProviderChoice;
    screens::handle_key(&mut state, enter());
    screens::handle_key(&mut state, enter());
    assert_eq!(state.screen, Screen::SignInTarget);
    assert_eq!(state.sign_in_target_selected, 1);
}

#[test]
fn provider_choice_carries_per_provider_allow_mistral_api_key_setup() {
    let mut status = custom_status();
    status.oidc_enabled = true;
    status.allow_mistral_api_key_setup = Some(false);
    status.provider.allow_mistral_api_key_setup = Some(true);
    if let Some(mistral) = status.mistral_provider.as_mut() {
        mistral.allow_mistral_api_key_setup = Some(false);
    }
    let mut state = OnboardingState {
        offers_provider_choice: true,
        ..OnboardingState::default()
    };
    wizard::seed(&mut state, &status);
    assert_eq!(
        state.context.provider.allow_mistral_api_key_setup,
        Some(true)
    );

    state.screen = Screen::ProviderChoice;
    screens::handle_key(&mut state, enter());
    assert_eq!(state.context.provider.name, "mistral");
    assert_eq!(
        state.context.provider.allow_mistral_api_key_setup,
        Some(false)
    );

    screens::handle_key(&mut state, esc());
    screens::handle_key(&mut state, down());
    screens::handle_key(&mut state, enter());
    assert_eq!(state.context.provider.name, "custom-provider");
    assert_eq!(
        state.context.provider.allow_mistral_api_key_setup,
        Some(true)
    );
}
