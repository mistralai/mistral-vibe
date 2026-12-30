//! User tip rendering: muted `Tip:` text with bold inline shortcuts.

use ratatui::style::Modifier;
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use super::{feedback_bar, loading, narrator, notice, styled_text, theme};
use crate::app::{App, Status};
use crate::focus::Focus;
use crate::user_hints::ActiveTip;

/// Minimum screen height needed before reserving rows for a tip.
pub const MIN_SCREEN_HEIGHT: u16 = 12;
/// Leads every tip so it reads as injected by Vibe, not part of the reply.
const PREFIX: &str = "?\u{a0}Tip: ";

/// Whether the UI is calm enough to introduce a new working tip.
pub fn can_show_initial(app: &App) -> bool {
    app.focus() == Focus::Composer
        && !app.code_preview.shown
        && !crate::rail::window_open(app)
        && app.subagents.viewed_subagent_id.is_none()
        && app.completion.entries.is_empty()
        && app.reverse_search.is_none()
        && app.queue.selected.is_none()
        && app.chat_input.input.is_empty()
        && app.view.scroll == 0
        && notice::width(app) == 0
        && feedback_bar::width(app) == 0
        && narrator::width(app) == 0
}

/// The tip currently eligible to paint at `(width, screen_height)`, if any.
fn visible(app: &App, width: u16, screen_height: u16) -> Option<ActiveTip> {
    if screen_height < MIN_SCREEN_HEIGHT || !matches!(app.session.status, Status::Generating { .. })
    {
        return None;
    }
    let tip = app.user_hints.active()?;
    if app.focus() != Focus::Composer
        || !app.chat_input.input.is_empty()
        || crate::rail::window_open(app)
        || app.subagents.viewed_subagent_id.is_some()
        || !app.completion.entries.is_empty()
        || app.reverse_search.is_some()
        || app.queue.selected.is_some()
        || feedback_bar::width(app) > 0
        || narrator::width(app) > 0
        || loading::failure::rows(app, width) > 0
        || notice::block_rows(app, width, width) > 0
    {
        return None;
    }
    // Suppress introducing a new tip over a notice, but keep a rendered tip stable on copy notices.
    if !tip.rendered && (app.code_preview.shown || notice::width(app) > 0 || app.view.scroll > 0) {
        return None;
    }
    Some(tip)
}

/// The visible working tip wrapped to `width`, or `None` when hidden.
pub(super) fn lines(app: &App, width: u16, screen_height: u16) -> Option<TipLines> {
    let tip = visible(app, width, screen_height)?;
    tip_lines(tip.text, width)
}

pub type TipLines = Vec<(Line<'static>, Option<u16>)>;

/// The styled tip and its soft-wrap gaps for copy.
pub fn tip_lines(text: &str, width: u16) -> Option<TipLines> {
    let width = usize::from(width);
    if width < PREFIX.width() {
        return None;
    }
    // On ANSI the bold spans are DIM+BOLD on the default foreground; terminals render that differently.
    let body = theme::muted_style();
    let bold = body.add_modifier(Modifier::BOLD);
    let spans: Vec<_> = std::iter::once(Span::styled(PREFIX, bold))
        .chain(text.split('`').enumerate().map(|(index, part)| {
            if index % 2 == 0 {
                Span::styled(part.to_owned(), body)
            } else if part.width() <= width {
                Span::styled(part.replace(' ', "\u{a0}"), bold)
            } else {
                Span::styled(part.to_owned(), bold)
            }
        }))
        .collect();
    let lines = styled_text::wrap_hard_folded(&spans, width)
        .into_iter()
        .map(|(mut spans, gap)| {
            // Keep shortcuts together during wrapping, but copy ordinary spaces.
            for span in &mut spans {
                if span.content.contains('\u{a0}') {
                    span.content = span.content.replace('\u{a0}', " ").into();
                }
            }
            (Line::from(spans).style(body), gap)
        })
        .collect();
    Some(lines)
}
