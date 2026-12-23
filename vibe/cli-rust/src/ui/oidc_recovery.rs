//! Bottom-app renderer for the interactive 401 -> OIDC sign-in recovery prompt.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;

use super::{bottom_app, hint_line, list_cursor, popup_box, theme};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::mouse::{self, MouseTarget};
use crate::oidc_recovery::{Phase, RecoveryReason, SignInView};
use crate::utils::text::wrap_hard;

const STORED_KEY_TITLE: &str = "Mistral API key rejected";
const EXPIRED_SIGN_IN_TITLE: &str = "Mistral sign-in expired";
const SIGNING_IN_TITLE: &str = "Signing in with Mistral";
const STORED_KEY_NOTE: &str = "Your stored Mistral API key was rejected or revoked. Sign in with your Mistral account or enter a new API key to continue.";
const EXPIRED_SIGN_IN_NOTE: &str = "Your Mistral sign-in expired, so Mistral models and connectors are unavailable. Sign in again now, or press Esc to dismiss and run /login anytime.";
const STORED_KEY_OPTIONS: [(&str, &str); 2] = [
    (
        "Sign in with Mistral",
        "Sign in with your browser or device code",
    ),
    ("Enter a new API key", "Save a new Mistral API key"),
];
const EXPIRED_SIGN_IN_OPTIONS: [(&str, &str); 1] = [(
    "Sign in with Mistral",
    "Sign in with your browser or device code",
)];
const STORED_KEY_HINTS: [Hint; 3] = [
    (key::ARROWS, action::NAVIGATE),
    hints::SELECT,
    (key::ESC, action::DISMISS),
];
const EXPIRED_SIGN_IN_HINTS: [Hint; 2] = [hints::SELECT, (key::ESC, action::DISMISS)];

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    app.view.input_area = Rect::default();
    match &app.oidc_recovery.phase {
        Phase::Prompt => draw_prompt(app, f, area),
        Phase::SigningIn(_) => draw_signing_in(app, f, area),
    }
}

fn draw_prompt(app: &mut App, f: &mut Frame, area: Rect) {
    let inner = area.width.saturating_sub(4).max(1) as usize;
    let (title, note, options, hints): (&str, &str, &[(&str, &str)], &[Hint]) =
        match app.oidc_recovery.reason {
            RecoveryReason::StoredApiKey => (
                STORED_KEY_TITLE,
                STORED_KEY_NOTE,
                &STORED_KEY_OPTIONS,
                &STORED_KEY_HINTS,
            ),
            RecoveryReason::ExpiredSignIn | RecoveryReason::ManualLogin => (
                EXPIRED_SIGN_IN_TITLE,
                EXPIRED_SIGN_IN_NOTE,
                &EXPIRED_SIGN_IN_OPTIONS,
                &EXPIRED_SIGN_IN_HINTS,
            ),
        };
    let note_lines = wrap_hard(note, inner);
    let retry_lines: Vec<String> = app
        .oidc_recovery
        .retry_message
        .as_deref()
        .map(|msg| wrap_hard(msg, inner))
        .unwrap_or_default();
    let retry_rows = if retry_lines.is_empty() {
        0
    } else {
        retry_lines.len() + 1
    };
    let extra = hint_line::extra(hints, area.width);
    // Borders (2) + title (1) + blank (1) + note + optional retry + blank (1) + options + blank (1) + footer (1).
    let height = (7 + note_lines.len() + retry_rows + options.len()) as u16 + extra;
    bottom_app::draw(
        app,
        f,
        area,
        height,
        bottom_app::Kind::OidcRecovery,
        |app, f, box_area| {
            if box_area.height < 6 || box_area.width < 8 {
                return;
            }
            popup_box::frame(f, box_area, theme::on_bg::border());
            popup_box::title(f, box_area, title);
            let x = box_area.x + 2;
            let width = box_area.width.saturating_sub(4);
            let max_y = box_area.bottom().saturating_sub(2 + extra);
            let mut y = box_area.y + 3;
            let base = theme::on_bg::plain().fg(theme::foreground());
            for line in &note_lines {
                if y >= max_y {
                    break;
                }
                f.buffer_mut().set_stringn(x, y, line, width as usize, base);
                y += 1;
            }
            if !retry_lines.is_empty() {
                y += 1;
                let warn = theme::on_bg::plain().fg(theme::text_warning());
                for line in &retry_lines {
                    if y >= max_y {
                        break;
                    }
                    f.buffer_mut().set_stringn(x, y, line, width as usize, warn);
                    y += 1;
                }
            }
            y += 1;
            let visible_rows = max_y.saturating_sub(y).min(options.len() as u16);
            let list_area = Rect::new(x, y, width, visible_rows);
            let selected = app.oidc_recovery.list.selected();
            for (index, (label, detail)) in options.iter().enumerate().take(visible_rows as usize) {
                let row = Rect::new(x, y + index as u16, width, 1);
                let highlighted = index == selected;
                if highlighted {
                    list_cursor::paint(f, row);
                }
                let (text_style, dim_style) =
                    list_cursor::styles_on(highlighted, theme::background());
                let label_text = format!(" {label}");
                let label_cols = label_text.chars().count() as u16;
                f.buffer_mut().set_stringn(
                    row.x,
                    row.y,
                    &label_text,
                    row.width as usize,
                    text_style,
                );
                let sep = " — ";
                let detail_x = row.x.saturating_add(label_cols);
                if detail_x < row.right() {
                    let remaining = row.right().saturating_sub(detail_x) as usize;
                    f.buffer_mut().set_stringn(
                        detail_x,
                        row.y,
                        format!("{sep}{detail}"),
                        remaining,
                        dim_style,
                    );
                }
            }
            mouse::register_region(app, list_area, MouseTarget::OidcRecovery);
            app.oidc_recovery.list.layout_rows(options.len(), list_area);
            hint_line::draw_footer(f, box_area, hints);
        },
    );
}

fn draw_signing_in(app: &mut App, f: &mut Frame, area: Rect) {
    let Phase::SigningIn(view) = &app.oidc_recovery.phase else {
        return;
    };
    let inner = area.width.saturating_sub(4).max(1) as usize;
    let body = signing_in_lines(view, inner);
    let hints = signing_in_hints(view);
    let extra = hint_line::extra(&hints, area.width);
    // Borders (2) + title (1) + blank (1) + body + blank (1) + footer (1).
    let height = (6 + body.len()) as u16 + extra;
    bottom_app::draw(
        app,
        f,
        area,
        height,
        bottom_app::Kind::OidcRecovery,
        |_app, f, box_area| {
            if box_area.height < 6 || box_area.width < 8 {
                return;
            }
            popup_box::frame(f, box_area, theme::on_bg::border());
            popup_box::title(f, box_area, SIGNING_IN_TITLE);
            let x = box_area.x + 2;
            let width = box_area.width.saturating_sub(4) as usize;
            let max_y = box_area.bottom().saturating_sub(2 + extra);
            for (y, (line, style)) in (box_area.y + 3..max_y).zip(&body) {
                f.buffer_mut().set_stringn(x, y, line, width, *style);
            }
            hint_line::draw_footer(f, box_area, &hints);
        },
    );
}

fn signing_in_lines(view: &SignInView, width: usize) -> Vec<(String, Style)> {
    let base = theme::on_bg::plain().fg(theme::foreground());
    let muted = theme::on_bg::muted();
    let accent = theme::on_bg::plain()
        .fg(theme::primary())
        .add_modifier(Modifier::BOLD);
    let mut lines: Vec<(String, Style)> = Vec::new();
    if let (Some(uri), Some(code)) = (view.verification_uri.as_deref(), view.user_code.as_deref()) {
        if let Some(reason) = view.fallback_reason {
            lines.extend(
                wrap_hard(reason.notice(), width)
                    .into_iter()
                    .map(|line| (line, muted)),
            );
            lines.push((String::new(), base));
        }
        lines.extend(
            wrap_hard(&format!("Open: {uri}"), width)
                .into_iter()
                .map(|line| (line, base)),
        );
        lines.push((format!("Code: {code}"), accent));
        lines.push((String::new(), base));
    } else if let Some(url) = view.sign_in_url.as_deref() {
        lines.extend(wrap_hard(url, width).into_iter().map(|line| (line, muted)));
        lines.push((String::new(), base));
    }
    lines.extend(
        wrap_hard(&view.status, width)
            .into_iter()
            .map(|line| (line, muted)),
    );
    lines
}

fn signing_in_hints(view: &SignInView) -> Vec<Hint> {
    let mut result = Vec::new();
    if !view.is_device_flow && view.sign_in_url.is_some() {
        result.push((key::ENTER, action::OPEN));
    }
    if view.sign_in_url.is_some()
        || view.verification_uri_complete.is_some()
        || view.verification_uri.is_some()
    {
        result.push(("c", action::COPY));
    }
    if view.can_switch_to_device_flow() {
        result.push(("d", action::USE_DEVICE_CODE));
    }
    result.push(hints::CANCEL);
    result
}
