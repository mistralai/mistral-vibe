//! Auth-method, sign-in-target, and browser/device sign-in key handling for onboarding.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent};

use super::context::configured_custom_target;
use super::domain::{apply_mistral_default, reset_custom_domain_inputs};
use super::{Action, BrowserSignInState, OnboardingState, Screen, SignInVariant};
use crate::server::Client;
use crate::setup::auth::browser_sign_in::{self, SignInHandle};
use crate::setup::auth::rpc::OidcFlow;

impl OnboardingState {
    /// Whether `Screen::AuthMethod` exposes device-code sign-in as a dedicated third option.
    pub fn offers_device_code_option(&self) -> bool {
        self.offers_provider_choice && self.context.uses_oidc(true)
    }

    /// Initial highlighted auth-method row: browser on local displays, device code when headless/SSH.
    pub fn default_auth_method_selected(&self) -> usize {
        usize::from(self.offers_device_code_option() && self.context.uses_oidc_device_flow())
    }

    /// Explicit browser override when entering `SignInTarget` against a server device default.
    fn browser_target_flow_override(&self) -> Option<OidcFlow> {
        (self.offers_device_code_option() && self.context.uses_oidc_device_flow())
            .then_some(OidcFlow::Browser)
    }

    /// Whether the active browser OIDC sign-in screen can switch in place to device-code flow.
    pub fn can_switch_to_device_flow(&self) -> bool {
        self.context.uses_oidc(self.sign_in_target_selected == 0)
            && !self.browser_sign_in.device_flow
            && self.browser_sign_in.device_code.is_none()
            && !self.browser_sign_in.is_finishing()
            && (self.browser_sign_in.sign_in_url.is_some()
                || self.browser_sign_in.variant == SignInVariant::Error)
    }
}

pub(super) fn handle_auth_method(state: &mut OnboardingState, key: KeyEvent) -> Option<Action> {
    let offers_device = state.offers_device_code_option();
    let count = if offers_device { 3 } else { 2 };
    match key.code {
        KeyCode::Up | KeyCode::Char('k') | KeyCode::Down | KeyCode::Char('j') => {
            let down = matches!(key.code, KeyCode::Down | KeyCode::Char('j'));
            state.auth_method_selected =
                crate::list_nav::wrap(state.auth_method_selected, count, down);
            None
        }
        KeyCode::Enter => {
            if state.auth_method_selected == 0 {
                state.direct_device_sign_in = false;
                if state.context.pinned_console_url.is_some() {
                    state.oidc_flow_override = None;
                    reset_custom_domain_inputs(state);
                    state.screen = Screen::CustomDomain;
                    return None;
                }
                state.oidc_flow_override = state.browser_target_flow_override();
                state.sign_in_target_selected =
                    usize::from(configured_custom_target(&state.config.provider).is_some());
                state.screen = Screen::SignInTarget;
                None
            } else if offers_device && state.auth_method_selected == 1 {
                state.context = state.config.clone();
                state.sign_in_target_selected = 0;
                state.override_confirm_armed = false;
                state.direct_device_sign_in = true;
                state.oidc_flow_override = Some(OidcFlow::Device);
                state.screen = Screen::BrowserSignIn;
                Some(Action::StartBrowserSignIn)
            } else {
                state.direct_device_sign_in = false;
                state.oidc_flow_override = None;
                state.screen = Screen::ApiKey;
                Some(Action::AbortSignIn)
            }
        }
        KeyCode::Esc => {
            state.screen = state.before_auth();
            None
        }
        _ => None,
    }
}

pub(super) fn handle_sign_in_target(state: &mut OnboardingState, key: KeyEvent) -> Option<Action> {
    match key.code {
        KeyCode::Up | KeyCode::Char('k') | KeyCode::Down | KeyCode::Char('j') => {
            let down = matches!(key.code, KeyCode::Down | KeyCode::Char('j'));
            state.override_confirm_armed = false;
            let selected = state.sign_in_target_selected;
            state.sign_in_target_selected = crate::list_nav::wrap(selected, 2, down);
            None
        }
        KeyCode::Enter => {
            if state.sign_in_target_selected == 0 {
                if state.context.uses_oidc(true) {
                    state.context = state.config.clone();
                    state.override_confirm_armed = false;
                    state.screen = Screen::BrowserSignIn;
                    return Some(Action::StartBrowserSignIn);
                }
                let configured = configured_custom_target(&state.config.provider);
                if let Some(domain) = configured.filter(|_| !state.override_confirm_armed) {
                    state.override_confirm_domain = domain;
                    state.override_confirm_armed = true;
                    return None;
                }
                state.override_confirm_armed = false;
                apply_mistral_default(&mut state.context);
                state.screen = Screen::BrowserSignIn;
                Some(Action::StartBrowserSignIn)
            } else {
                state.override_confirm_armed = false;
                state.oidc_flow_override = None;
                state.direct_device_sign_in = false;
                reset_custom_domain_inputs(state);
                state.screen = Screen::CustomDomain;
                None
            }
        }
        KeyCode::Esc => {
            state.override_confirm_armed = false;
            state.oidc_flow_override = None;
            state.screen = Screen::AuthMethod;
            None
        }
        _ => None,
    }
}

pub(super) fn handle_browser_sign_in(state: &mut OnboardingState, key: KeyEvent) -> Option<Action> {
    if state.browser_sign_in.is_finishing() {
        return None;
    }
    match key.code {
        KeyCode::Char('r') if state.browser_sign_in.variant == SignInVariant::Error => {
            Some(Action::RetrySignIn)
        }
        KeyCode::Char('c') if state.browser_sign_in.sign_in_url.is_some() => {
            Some(Action::CopySignInUrl)
        }
        KeyCode::Char('d') if key.modifiers.is_empty() && state.can_switch_to_device_flow() => {
            state.oidc_flow_override = Some(OidcFlow::Device);
            Some(Action::SwitchToDeviceFlow)
        }
        KeyCode::Char('m') => {
            state.direct_device_sign_in = false;
            state.oidc_flow_override = None;
            state.screen = Screen::ApiKey;
            Some(Action::AbortSignIn)
        }
        KeyCode::Esc => {
            // Backing out abandons any attempted custom domain so later API-key submit stays clean.
            state.context = state.config.clone();
            if state.direct_device_sign_in {
                state.direct_device_sign_in = false;
                state.oidc_flow_override = None;
                state.screen = Screen::AuthMethod;
            } else if state.context.pinned_console_url.is_some() {
                state.oidc_flow_override = None;
                state.screen = Screen::CustomDomain;
            } else {
                state.oidc_flow_override = state.browser_target_flow_override();
                state.screen = Screen::SignInTarget;
            }
            Some(Action::AbortSignIn)
        }
        _ => None,
    }
}

/// Start, retry, or switch an onboarding browser/device sign-in flow, cancelling any prior attempt.
pub(super) fn start_or_switch_sign_in(
    wizard: &mut OnboardingState,
    sign_in_rx: &mut Option<SignInHandle>,
    client: &Arc<Client>,
    action: Action,
) {
    let uses_oidc = wizard
        .context
        .uses_oidc(wizard.sign_in_target_selected == 0);
    if matches!(action, Action::SwitchToDeviceFlow) {
        if !uses_oidc {
            return;
        }
        wizard.oidc_flow_override = Some(OidcFlow::Device);
    }
    let prev_done = sign_in_rx
        .take()
        .and_then(SignInHandle::cancel_and_take_done);
    let flow = uses_oidc.then_some(wizard.oidc_flow_override).flatten();
    *sign_in_rx = Some(if uses_oidc {
        crate::setup::auth::oidc::spawn_with_flow(client.clone(), flow, prev_done)
    } else {
        browser_sign_in::spawn(
            wizard
                .context
                .provider
                .browser_auth_base_url
                .as_deref()
                .unwrap_or_default(),
            wizard
                .context
                .provider
                .browser_auth_api_base_url
                .as_deref()
                .unwrap_or_default(),
            wizard.context.provider.browser_auth_allow_origin_rewrite,
            wizard.context.enable_system_trust_store,
        )
    });
    let device_flow = uses_oidc
        && match wizard.oidc_flow_override {
            Some(OidcFlow::Device) => true,
            Some(OidcFlow::Browser) => false,
            _ => {
                wizard.context.uses_oidc_device_flow()
                    || (matches!(action, Action::RetrySignIn) && wizard.browser_sign_in.device_flow)
            }
        };
    wizard.browser_sign_in = BrowserSignInState {
        running: true,
        variant: SignInVariant::Pending,
        device_flow,
        ..Default::default()
    };
    tracing::info!("browser sign-in started from onboarding");
}
