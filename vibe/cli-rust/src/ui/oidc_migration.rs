//! Bottom-app renderer for the Phase 1 OIDC soft-migration prompt, sign-in progress, and tenant picker.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::tenant_picker::PANE_HEADER_HEIGHT;
use super::{bottom_app, hint_line, list_cursor, popup_box, tenant_picker, theme};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::mouse::{self, MouseTarget};
use crate::oidc_migration::{Phase, SignInView, CHOICE_COUNT};
use crate::utils::text::wrap_hard;

const PROMPT_TITLE: &str = "Switch to Mistral account sign-in";
const SIGNING_IN_TITLE: &str = "Switching to Mistral account sign-in";
const PROMPT_NOTE: &str = "Personal Vibe API keys are being deprecated. Sign in to unlock remote control and upcoming features.";
const PAYG_PROMPT_NOTE: &str = "Sign in with your Mistral account so we can deliver remote control and other upcoming features.";
const OPTIONS: [(&str, &str); CHOICE_COUNT] =
    [("Switch now", "Sign in with your browser or device code")];
const PROMPT_HINTS: [Hint; 2] = [hints::SELECT, (key::ESC, action::LATER)];

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    app.view.input_area = Rect::default();
    match &app.oidc_migration.phase {
        Phase::Prompt => draw_prompt(app, f, area),
        Phase::SigningIn(_) => draw_signing_in(app, f, area),
        Phase::SelectTenant(_) => draw_select_tenant(app, f, area),
    }
}

fn draw_prompt(app: &mut App, f: &mut Frame, area: Rect) {
    let inner = area.width.saturating_sub(4).max(1) as usize;
    let note = if app.oidc_migration.is_payg_plan {
        PAYG_PROMPT_NOTE
    } else {
        PROMPT_NOTE
    };
    let note_lines = wrap_hard(note, inner);
    let extra = hint_line::extra(&PROMPT_HINTS, area.width);
    let height = (7 + note_lines.len() + OPTIONS.len()) as u16 + extra;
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
            popup_box::title(f, box_area, PROMPT_TITLE);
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
            y += 1;
            let visible_rows = max_y.saturating_sub(y).min(OPTIONS.len() as u16);
            let list_area = Rect::new(x, y, width, visible_rows);
            let selected = app.oidc_migration.list.selected();
            for (index, (label, detail)) in OPTIONS.iter().enumerate().take(visible_rows as usize) {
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
                .layout_rows(OPTIONS.len(), list_area);
            hint_line::draw_footer(f, box_area, &PROMPT_HINTS);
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

fn draw_select_tenant(app: &mut App, f: &mut Frame, area: Rect) {
    let inner = area.width.saturating_sub(4).max(1) as usize;
    let (title, visible_count, hints, filter_prompt, submitting, error_lines) =
        match &app.oidc_migration.phase {
            Phase::SelectTenant(view) => {
                let error_lines = view
                    .picker
                    .error
                    .as_deref()
                    .map(|msg| wrap_hard(msg, inner))
                    .unwrap_or_default();
                (
                    view.picker.title(),
                    view.picker.visible_rows(),
                    view.picker.hints(),
                    view.picker.filter_prompt(),
                    view.submitting,
                    error_lines,
                )
            }
            _ => return,
        };
    let extra = hint_line::extra(&hints, area.width);
    let panes_wanted = PANE_HEADER_HEIGHT as usize + visible_count;
    let error_h = if error_lines.is_empty() {
        0
    } else {
        1 + error_lines.len()
    };
    let height = (8 + panes_wanted + error_h) as u16 + extra;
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
            let y = box_area.y + 3;
            if y < max_y {
                let (text, style) = if submitting {
                    ("Saving selection...".to_owned(), theme::on_bg::muted())
                } else if filter_prompt.1 {
                    (filter_prompt.0.clone(), theme::on_bg::muted())
                } else {
                    (
                        filter_prompt.0.clone(),
                        theme::on_bg::plain().fg(theme::foreground()),
                    )
                };
                f.buffer_mut()
                    .set_stringn(x, y, &text, width as usize, style);
            }
            let panes_y = y + 2;
            let avail = max_y.saturating_sub(panes_y).saturating_sub(error_h as u16);
            let panes_h = avail.min(panes_wanted as u16);
            let panes_area = Rect::new(x, panes_y, width, panes_h);
            if let Phase::SelectTenant(view) = &mut app.oidc_migration.phase {
                tenant_picker::draw_panes(&mut view.picker, f, panes_area);
            }
            if panes_h > 0 {
                mouse::register_region(app, panes_area, MouseTarget::OidcMigration);
            }
            if !error_lines.is_empty() {
                let err_start = panes_y.saturating_add(panes_h).saturating_add(1);
                let err_style = theme::on_bg::plain().fg(theme::error());
                for (err_y, line) in (err_start..max_y).zip(&error_lines) {
                    f.buffer_mut()
                        .set_stringn(x, err_y, line, width as usize, err_style);
                }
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
    result.push(hints::CANCEL);
    result
}
