//! Full-screen ratatui rendering for the onboarding wizard. `mod.rs` owns the
//! screen dispatch and the background fill; each screen renders its own body.

mod api_key;
mod browser_sign_in;
mod custom_domain;
mod device_sign_in;
mod hint_row;
mod input;
mod options;
mod panel;
mod selection;
mod tenant_selection;
mod theme_selection;
mod welcome;

use std::borrow::Cow;

use ratatui::layout::{Alignment, Rect};
use ratatui::style::Style;
use ratatui::widgets::{Paragraph, Wrap};
use ratatui::Frame;

use crate::app::App;

use super::{OnboardingState, Screen};

/// Lay out the onboarding wizard and draw the active screen.
pub fn draw(app: &mut App, wizard: &mut OnboardingState, f: &mut Frame, area: Rect) {
    // Paint the theme background on every cell first; widgets set only fg.
    f.buffer_mut()
        .set_style(area, Style::default().bg(crate::ui::theme::background()));
    // The wizard owns the screen: rebuild the shared link hitmap and selection
    // chrome like the transcript and bottom-app painters do.
    app.view.link_hitmap.clear();
    app.view.bottom_app_selection_chrome.clear();
    app.view.bottom_app_selection_folds = crate::selection::Folds::default();
    let chat_frame = app.view.banner.chat_frame();
    // Read the option-screen inputs before the screens take `app` mutably.
    let auth_selected = wizard.auth_method_selected;
    let target_selected = wizard.sign_in_target_selected;
    let provider_selected = wizard.provider_selected;
    let active_provider = wizard
        .provider_choice
        .as_ref()
        .map(|choice| choice.active.name.clone())
        .unwrap_or_default();
    let override_warning = wizard
        .override_confirm_armed
        .then(|| wizard.override_confirm_domain.clone());
    let shell_key_override = wizard.context.shell_key_override.clone();
    let oidc_active = wizard.context.uses_oidc(true);
    let device_flow = wizard.context.uses_oidc_device_flow();
    let offers_device_option = wizard.offers_device_code_option();
    let target_device_flow = !offers_device_option && device_flow;
    let mut preview_box = None;
    match wizard.screen {
        Screen::Welcome => welcome::draw(wizard, f, area),
        Screen::ThemeSelection => preview_box = theme_selection::draw(app, wizard, f, area),
        Screen::ProviderChoice => options::draw(
            app,
            wizard,
            f,
            area,
            provider_selected,
            "What do you want to set up?",
            &format!("Your active model uses {active_provider}"),
            Cow::Owned(options::provider_opts(&active_provider)),
            &chat_frame,
            None,
            None,
        ),
        Screen::AuthMethod => {
            let notice = shell_key_override.as_deref().map(|env_var| {
                if oidc_active {
                    options::shell_override_oidc_auth_notice(env_var)
                } else {
                    options::shell_override_notice(env_var)
                }
            });
            options::draw(
                app,
                wizard,
                f,
                area,
                auth_selected,
                "Welcome to Mistral Vibe",
                "Choose your sign in method",
                Cow::Borrowed(options::auth_opts(offers_device_option, device_flow)),
                &chat_frame,
                None,
                notice.as_deref(),
            );
        }
        Screen::SignInTarget => {
            let notice = shell_key_override.as_deref().map(|env_var| {
                if oidc_active {
                    options::shell_override_oidc_target_notice(env_var)
                } else {
                    options::shell_override_notice(env_var)
                }
            });
            options::draw(
                app,
                wizard,
                f,
                area,
                target_selected,
                options::sign_in_target_title(target_device_flow),
                "Where do you sign in?",
                Cow::Borrowed(options::target_opts(target_device_flow)),
                &chat_frame,
                override_warning.as_deref(),
                notice.as_deref(),
            );
        }
        Screen::CustomDomain => custom_domain::draw(app, wizard, f, area, &chat_frame),
        Screen::BrowserSignIn => browser_sign_in::draw(app, wizard, f, area, &chat_frame),
        Screen::TenantSelection => tenant_selection::draw(app, wizard, f, area, &chat_frame),
        Screen::ApiKey => api_key::draw(app, wizard, f, area, &chat_frame),
    }
    selection::finish(app, f, area, preview_box);
}

/// The fallback when a screen cannot fit: a wrapped, centered notice instead
/// of a blank screen.
fn draw_too_small(f: &mut Frame, area: Rect) {
    let notice = Paragraph::new("Enlarge terminal to continue")
        .style(crate::ui::theme::muted_style())
        .alignment(Alignment::Center)
        .wrap(Wrap { trim: true });
    let height = (notice.line_count(area.width) as u16).min(area.height);
    let y = area.y + (area.height - height) / 2;
    f.render_widget(notice, Rect::new(area.x, y, area.width, height));
}
