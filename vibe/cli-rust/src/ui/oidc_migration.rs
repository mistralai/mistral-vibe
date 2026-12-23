//! Bottom-app renderer for the OIDC migration prompt (soft and forced modes), sign-in progress, and tenant picker.

mod tenant;

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::{bottom_app, hint_line, list_cursor, popup_box, theme};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::mouse::{self, MouseTarget};
use crate::oidc_migration::{Phase, SignInView, CHOICE_COUNT};
use crate::utils::text::wrap_hard;

const PROMPT_TITLE: &str = "Switch to Mistral account sign-in";
const FORCED_PROMPT_TITLE: &str = "Sign in with your Mistral account";
const SIGNING_IN_TITLE: &str = "Switching to Mistral account sign-in";
const PROMPT_NOTE: &str = "Personal Vibe API keys are being deprecated. Sign in to unlock remote control and upcoming features.";
const PAYG_PROMPT_NOTE: &str = "Sign in with your Mistral account so we can deliver remote control and other upcoming features.";
const FORCED_PROMPT_NOTE: &str =
    "Legacy Vibe API keys are retiring — press Enter to sign in with your Mistral account.";
const OPTIONS: [(&str, &str); CHOICE_COUNT] =
    [("Switch now", "Sign in with your browser or device code")];
const FORCED_OPTIONS: [(&str, &str); CHOICE_COUNT] =
    [("Sign in now", "Sign in with your browser or device code")];
const PROMPT_HINTS: [Hint; 2] = [hints::SELECT, (key::ESC, action::LATER)];
const FORCED_PROMPT_HINTS: [Hint; 2] = [(key::ENTER, action::SIGN_IN), (key::CTRL_C, action::QUIT)];

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    app.view.input_area = Rect::default();
    match &app.oidc_migration.phase {
        Phase::Prompt => draw_prompt(app, f, area),
        Phase::SigningIn(_) => draw_signing_in(app, f, area),
        Phase::SelectTenant(_) => tenant::draw_select_tenant(app, f, area),
    }
}

fn draw_prompt(app: &mut App, f: &mut Frame, area: Rect) {
    let forced = app.oidc_migration.mode.is_forced();
    let inner = area.width.saturating_sub(4).max(1) as usize;
    let title = if forced {
        FORCED_PROMPT_TITLE
    } else {
        PROMPT_TITLE
    };
    let note = if forced {
        FORCED_PROMPT_NOTE
    } else if app.oidc_migration.is_payg_plan {
        PAYG_PROMPT_NOTE
    } else {
        PROMPT_NOTE
    };
    let options = if forced { &FORCED_OPTIONS } else { &OPTIONS };
    let hints = if forced {
        &FORCED_PROMPT_HINTS
    } else {
        &PROMPT_HINTS
    };
    let note_lines = wrap_hard(note, inner);
    let retry_lines: Vec<String> = app
        .oidc_migration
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
    // Borders (2) + title (1) + blank (1) + note + optional retry + blank (1) + 1 option + blank (1) + footer (1).
    let height = (7 + note_lines.len() + retry_rows + options.len()) as u16 + extra;
    bottom_app::draw(
        app,
        f,
        area,
        height,
        bottom_app::Kind::OidcMigration,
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
            let selected = app.oidc_migration.list.selected();
            for (index, (label, detail)) in options.iter().enumerate().take(visible_rows as usize) {
                let row = Rect::new(x, y + index as u16, width, 1);
                let highlighted = index == selected;
                if highlighted {
                    list_cursor::paint(f, row);
                }
                let (text_style, dim_style) =
                    list_cursor::styles_on(highlighted, theme::background());
                let label_text = format!(" {label}");
                let label_cols = label_text.width() as u16;
                f.buffer_mut().set_stringn(
                    row.x,
                    row.y,
                    &label_text,
                    row.width as usize,
                    text_style,
                );
                let detail_x = row.x.saturating_add(label_cols);
                if detail_x < row.right() {
                    let remaining = row.right().saturating_sub(detail_x) as usize;
                    f.buffer_mut().set_stringn(
                        detail_x,
                        row.y,
                        format!(" — {detail}"),
                        remaining,
                        dim_style,
                    );
                }
            }
            mouse::register_region(app, list_area, MouseTarget::OidcMigration);
            app.oidc_migration
                .list
                .layout_rows(options.len(), list_area);
            hint_line::draw_footer(f, box_area, hints);
        },
    );
}

fn draw_signing_in(app: &mut App, f: &mut Frame, area: Rect) {
    let Phase::SigningIn(view) = &app.oidc_migration.phase else {
        return;
    };
    let inner = area.width.saturating_sub(4).max(1) as usize;
    let body = signing_in_lines(view, inner);
    let hints = signing_in_hints(view);
    let extra = hint_line::extra(&hints, area.width);
    let height = (6 + body.len()) as u16 + extra;
    bottom_app::draw(
        app,
        f,
        area,
        height,
        bottom_app::Kind::OidcMigration,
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
