//! What the preview says about the highlighted session above its conversation: how it began, where it works, what runs it, what it spent, who started it, its short ID.

use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::super::theme;
use crate::app::App;
use crate::selection::{fold, Fold, Folds};
use crate::sessions_page::{short_id, Session};
use crate::utils::paths::collapse_home;
use crate::utils::text::{ellipsize, format_compact_count};

/// The label column of a fact.
const LABEL: usize = 11;

/// The session's facts as `(label, value)` rows, most telling first; empty values are left out.
pub(super) fn of(app: &App, session: &Session) -> Vec<(&'static str, String)> {
    let page = &app.sessions_page;
    let folder = match (
        session.cwd.as_deref().map(collapse_home),
        session.cwd_missing,
    ) {
        (Some(folder), true) => format!("{folder} (deleted)"),
        (folder, _) => folder.unwrap_or_default(),
    };
    let model = model(app, session);
    let tokens = session
        .token_usage
        .filter(|usage| usage.input_tokens + usage.output_tokens > 0)
        .map(|usage| {
            format!(
                "{} in · {} out",
                format_compact_count(usage.input_tokens),
                format_compact_count(usage.output_tokens)
            )
        })
        .unwrap_or_default();
    let starter = session
        .started_by_session_id
        .as_deref()
        .and_then(|id| page.sessions.iter().find(|other| other.id == id))
        .map(|starter| starter.label().to_owned())
        .unwrap_or_default();
    let first = crate::utils::text::first_line(&session.preview)
        .trim()
        .to_owned();
    // The first prompt says what the session was about, unless the title is it.
    let first = match first == session.label() {
        true => String::new(),
        false => first,
    };
    [
        ("First", first),
        ("Folder", folder),
        ("Branch", session.branch().unwrap_or_default().to_owned()),
        ("Model", model),
        ("Tokens", tokens),
        ("Started by", starter),
        ("Id", short_id(&session.id).to_owned()),
    ]
    .into_iter()
    .filter(|(_, value)| !value.is_empty())
    .collect()
}

/// The model the session runs, by its display name, then its reasoning; a
/// session that pins none follows the default model.
fn model(app: &App, session: &Session) -> String {
    let picker = &app.model_picker;
    let name = match session.model.as_deref() {
        Some(alias) => picker
            .models
            .iter()
            .find(|model| model.alias == alias)
            .map_or(alias, |model| model.display_name.as_str())
            .to_owned(),
        None if picker.default_display_name.is_empty() => String::new(),
        None => format!("{} (default)", picker.default_display_name),
    };
    match (name.is_empty(), session.reasoning_effort.as_deref()) {
        (false, Some(effort)) => format!("{name} · {effort} reasoning"),
        (true, Some(effort)) => format!("{effort} reasoning"),
        _ => name,
    }
}

/// Paint the facts from row `y`, values wrapped under their column, as many rows as fit; returns the next row.
pub(super) fn draw(
    app: &App,
    session: &Session,
    f: &mut Frame,
    area: Rect,
    mut y: u16,
    folds: &mut Folds,
) -> u16 {
    let width = usize::from(area.width);
    let room = width.saturating_sub(LABEL).max(1);
    // Values wrap uncapped: long ones can fill the preview and leave no room for the conversation.
    for (label, value) in of(app, session) {
        for (index, (value, gap)) in fold::wrap_hard(&value, room).into_iter().enumerate() {
            if y >= area.bottom() {
                return y;
            }
            let label = if index == 0 { label } else { "" };
            super::super::runs::draw(f, area.x, y, area.right(), &row(label, &value, width));
            if let Some(fold) = Fold::hung(gap, LABEL as u16) {
                folds.rows.push((y, fold));
            }
            y += 1;
        }
    }
    y
}

/// One fact row of `width` cells: a muted label, then the value row `draw` wrapped to fit.
fn row(label: &str, value: &str, width: usize) -> Vec<(String, Style)> {
    let label = ellipsize(label, width.min(LABEL));
    let pad = LABEL.min(width).saturating_sub(label.width());
    vec![
        (format!("{label}{}", " ".repeat(pad)), theme::muted_style()),
        (value.to_owned(), theme::text(theme::foreground())),
    ]
}
