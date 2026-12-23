//! RFC 8628 device-authorization sign-in prompt for headless and SSH sessions.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::widgets::{Block, Borders};
use ratatui::Frame;

use super::browser_sign_in;
use super::panel::{render, Hint, Row, Subtitle, PANEL_WIDTH};
use crate::app::App;
use crate::setup::auth::sign_in_flow::OidcFallbackReason;
use crate::setup::wizard::sign_in::{BrowserSignInState, DeviceCodeInfo, SignInVariant};
use crate::setup::wizard::OnboardingState;
use crate::ui::theme;

/// Draw the device-flow sign-in screen: verification URI, user code, optional
/// complete URI, live status, and wizard key hints (or preparing/error chrome
/// before a device code arrives).
pub(super) fn draw(
    app: &mut App,
    wizard: &mut OnboardingState,
    f: &mut Frame,
    area: Rect,
    chat_frame: &str,
    device: Option<&DeviceCodeInfo>,
) {
    let state = wizard.browser_sign_in.clone();
    let content_width = area.width.min(PANEL_WIDTH).saturating_sub(2).max(1) as usize;
    let mut rows = vec![Row::Blank(1)];
    if let Some(device) = device {
        rows.push(Row::Text("1. Open this URL in a browser:".into()));
        rows.push(url_row(&device.verification_uri, content_width));
        rows.push(Row::Blank(1));
        rows.push(Row::Text("2. Enter this code:".into()));
        rows.push(Row::DeviceCode(device.user_code.clone()));
        if let Some(complete) = device.verification_uri_complete.as_deref() {
            rows.push(Row::Blank(1));
            rows.push(Row::Text("Or open directly:".into()));
            rows.push(url_row(complete, content_width));
        }
        rows.push(Row::Blank(1));
        rows.push(Row::DeviceStatus(state.clone()));
        if !state.is_finishing() {
            rows.push(Row::Blank(1));
            rows.push(Row::Text("Press c to copy the link.".into()));
        }
        rows.push(Row::Blank(1));
    } else {
        rows.push(Row::DeviceStatus(state.clone()));
        rows.push(Row::Blank(2));
    }
    rows.push(Row::Hint(Hint::for_sign_in(&state, false)));
    let subtitle = if let Some(device) = device {
        device
            .fallback_reason
            .map(OidcFallbackReason::notice)
            .unwrap_or("Open the link below on any device and enter the code")
    } else if state.variant == SignInVariant::Error {
        "Device sign-in could not start"
    } else {
        "Preparing device sign-in..."
    };
    render(
        app,
        wizard,
        f,
        area,
        chat_frame,
        "Sign in on another device",
        Subtitle::Muted(subtitle.into()),
        &rows,
    );
}

fn url_row(url: &str, content_width: usize) -> Row {
    if url.len() <= content_width {
        Row::Link(url.to_owned())
    } else {
        Row::UrlLines(crate::selection::fold::wrap_hard(url, content_width))
    }
}

/// Draw the highlighted user code inside a bordered card matching the wizard chrome.
pub(super) fn draw_code(f: &mut Frame, area: Rect, code: &str) {
    if area.width < 4 || area.height < 3 {
        return;
    }
    f.render_widget(
        Block::default()
            .borders(Borders::ALL)
            .border_style(Style::default().fg(theme::fixed::ONBOARDING_CARD_BORDER)),
        area,
    );
    let accent = Style::default().fg(theme::ORANGE);
    f.buffer_mut().set_string(area.x, area.y + 1, "│", accent);
    f.buffer_mut().set_stringn(
        area.x + 2,
        area.y + 1,
        code,
        area.width.saturating_sub(3) as usize,
        accent.add_modifier(Modifier::BOLD),
    );
}

/// Height in rows of the device-flow status line(s) at `width`.
pub(super) fn status_height(state: &BrowserSignInState, width: u16) -> u16 {
    if state.is_waiting() {
        1
    } else {
        crate::utils::text::wrap_hard(&state.message, width.max(1) as usize).len() as u16
    }
}

/// Draw the waiting, exchanging, success, or error status for the device flow.
pub(super) fn draw_status(f: &mut Frame, area: Rect, state: &BrowserSignInState) {
    let lines: Vec<String> =
        crate::utils::text::wrap_hard(&state.message, area.width.max(1) as usize)
            .into_iter()
            .take(area.height as usize)
            .collect();
    browser_sign_in::draw_status_lines(f, area.x, area.y, area.width, &lines, state);
}
