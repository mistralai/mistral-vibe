//! Per-screen key handling for the onboarding wizard.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::auth_screens::{handle_auth_method, handle_browser_sign_in, handle_sign_in_target};
use super::domain::{handle_custom_domain, validate_custom_domain_input};
use super::{Action, OnboardingInput, OnboardingState, Screen, ValidationState};
use crate::ui::theme;
use crate::utils::input_edit;

/// Handle a key press for the current screen. Returns an action to take, or
/// `None` when the key only moved wizard state.
pub fn handle_key(state: &mut OnboardingState, key: KeyEvent) -> Option<Action> {
    if key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('c') {
        return Some(Action::Cancel);
    }
    match state.screen {
        Screen::Welcome => handle_welcome(state, key),
        Screen::ThemeSelection => handle_theme(state, key),
        Screen::ProviderChoice => super::provider_choice::handle_key(state, key),
        Screen::AuthMethod => handle_auth_method(state, key),
        Screen::SignInTarget => handle_sign_in_target(state, key),
        Screen::CustomDomain => handle_custom_domain(state, key),
        Screen::BrowserSignIn => handle_browser_sign_in(state, key),
        Screen::TenantSelection => super::oidc_tenant::handle_key(state, key),
        Screen::ApiKey => handle_api_key(state, key),
    }
}

fn handle_welcome(state: &mut OnboardingState, key: KeyEvent) -> Option<Action> {
    if state.welcome_done && key.code == KeyCode::Enter {
        state.screen = Screen::ThemeSelection;
        return None;
    }
    if key.code == KeyCode::Esc {
        return Some(Action::Cancel);
    }
    None
}

fn handle_theme(state: &mut OnboardingState, key: KeyEvent) -> Option<Action> {
    match key.code {
        KeyCode::Up | KeyCode::Down | KeyCode::Char('j' | 'k') => {
            step_theme(state, matches!(key.code, KeyCode::Up | KeyCode::Char('k')));
            None
        }
        KeyCode::Enter => {
            state.screen = if state.provider_choice.is_some() {
                Screen::ProviderChoice
            } else if state.context.supports_browser_sign_in || state.context.oidc_enabled {
                Screen::AuthMethod
            } else {
                Screen::ApiKey
            };
            Some(Action::SelectTheme(state.theme_index))
        }
        KeyCode::Esc => {
            state.screen = Screen::Welcome;
            None
        }
        _ => None,
    }
}

/// Move the selection one option with wraparound, shared by the arrow keys
/// and the wheel (one option at a time).
pub(crate) fn step_theme(state: &mut OnboardingState, up: bool) {
    let total = crate::theme_picker::options().len().max(1);
    let step = if up { total - 1 } else { 1 };
    select_theme(state, state.theme_index + step);
}

/// Move the selection to `index` (wrapping) and repaint the wizard in that
/// theme; shared by the arrow keys, the wheel, and mouse clicks.
pub(crate) fn select_theme(state: &mut OnboardingState, index: usize) {
    let themes = crate::theme_picker::options().len();
    state.theme_index = index % themes.max(1);
    preview_selected_theme(state);
}

/// Repaint the wizard in the highlighted theme.
fn preview_selected_theme(state: &OnboardingState) {
    if let Some(name) = crate::theme_picker::options().get(state.theme_index) {
        if let Some(index) = theme::resolve(name) {
            theme::set_active_index(index);
        }
    }
}

/// Run one key through the chat input's own keymap and edit pipeline, so every
/// wizard input binds exactly what the composer binds.
pub(super) fn edit_key(input: &mut OnboardingInput, key: &KeyEvent) -> bool {
    let Some(action) = crate::keymap::action_for(key) else {
        return false;
    };
    if matches!(action, crate::chat_input::Action::Insert('\n')) {
        return false;
    }
    let mut anchor = None;
    crate::chat_input::apply(&action, &mut input.value, &mut input.cursor, &mut anchor);
    true
}

fn handle_api_key(state: &mut OnboardingState, key: KeyEvent) -> Option<Action> {
    match key.code {
        KeyCode::Esc => {
            state.screen = if state.context.supports_browser_sign_in
                || (state.context.oidc_enabled && state.provider_choice.is_none())
            {
                Screen::AuthMethod
            } else {
                state.before_auth()
            };
            None
        }
        KeyCode::Enter => {
            let key = state.api_key_input.value.trim().to_owned();
            if !key.is_empty() {
                Some(Action::SubmitApiKey(key))
            } else {
                state.api_key_input.validation =
                    ValidationState::Invalid("No API key provided.".into());
                None
            }
        }
        _ => {
            if edit_key(&mut state.api_key_input, &key) {
                validate_api_key_input(&mut state.api_key_input);
            }
            None
        }
    }
}

/// The API key input's live validation: empty is unvalidated, anything
/// else is valid (the key is only checked on submit).
fn validate_api_key_input(input: &mut OnboardingInput) {
    input.validation = if input.value.is_empty() {
        ValidationState::None
    } else {
        ValidationState::Valid
    };
}

/// Paste into the focused wizard input, dropping line breaks and revalidating.
pub fn paste(state: &mut OnboardingState, text: &str) {
    let text: String = text.chars().filter(|c| *c != '\n' && *c != '\r').collect();
    if text.is_empty() {
        return;
    }
    match state.screen {
        Screen::CustomDomain => {
            if state.context.pinned_console_url.is_some() {
                return;
            }
            let input = state.focused_custom_domain_input();
            input_edit::insert(&mut input.value, &mut input.cursor, &text);
            validate_custom_domain_input(state);
        }
        Screen::TenantSelection => state.tenant_picker.paste(&text),
        Screen::ApiKey => {
            input_edit::insert(
                &mut state.api_key_input.value,
                &mut state.api_key_input.cursor,
                &text,
            );
            validate_api_key_input(&mut state.api_key_input);
        }
        _ => {}
    }
}
