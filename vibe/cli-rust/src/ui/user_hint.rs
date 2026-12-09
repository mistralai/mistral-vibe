//! User tip rendering: muted `Tip:` lines with highlighted inline code spans.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::{feedback_bar, loading, narrator, notice, theme};
use crate::app::{App, Status};
use crate::focus::Focus;
use crate::user_hints::{ActiveTip, Kind};

/// Minimum columns a tip row needs; a narrower row hides it.
pub const MIN_TIP_WIDTH: u16 = 32;
/// Minimum screen height needed before reserving rows for a tip.
pub const MIN_SCREEN_HEIGHT: u16 = 12;
/// Leads every tip so it reads as injected by Vibe, not part of the reply.
const MARKER: &str = "? ";

/// Whether the UI is calm enough to introduce a new working or completion tip.
pub fn can_show_initial(app: &App) -> bool {
    app.focus() == Focus::Composer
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
    if !app.user_hints.enabled() || screen_height < MIN_SCREEN_HEIGHT {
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
    if !tip.rendered && notice::width(app) > 0 {
        return None;
    }
    match tip.kind {
        Kind::Working => {
            if !matches!(
                app.session.status,
                Status::Generating { .. } | Status::Ready
            ) {
                return None;
            }
            if !tip.rendered && app.view.scroll > 0 {
                return None;
            }
        }
        Kind::Completion => {
            if !matches!(app.session.status, Status::Ready)
                || app.view.command_loading
                || !app.queue.is_empty()
                || app.view.scroll > 0
            {
                return None;
            }
        }
    }
    Some(tip)
}

/// The visible tip of `kind` on one row of `width`, or `None` when hidden.
pub fn line(app: &App, kind: Kind, width: u16, screen_height: u16) -> Option<Line<'static>> {
    let tip = visible(app, width, screen_height).filter(|tip| tip.kind == kind)?;
    tip_line(tip.text, width)
}

/// Rows the visible tip of `kind` takes (0 or 1).
pub fn rows(app: &App, kind: Kind, width: u16, screen_height: u16) -> u16 {
    u16::from(line(app, kind, width, screen_height).is_some())
}

/// Paint the tip `line` on the top row of `area` and count tip exposure.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect, line: Line<'static>) {
    if area.height == 0 || area.width == 0 {
        return;
    }
    f.render_widget(line, Rect { height: 1, ..area });
    app.user_hints.mark_rendered();
}

/// The styled `? Tip:` row, cut after the last whole word with `…` when wider than `width`; `None` under `MIN_TIP_WIDTH`.
pub fn tip_line(text: &str, width: u16) -> Option<Line<'static>> {
    const PREFIX: &str = "Tip: ";
    const ELLIPSIS: &str = "…";
    if width < MIN_TIP_WIDTH {
        return None;
    }
    let body_style = theme::muted_style();
    let code_style = theme::text(theme::secondary());
    let words = tokenize_words(text, body_style, code_style);
    let word_width =
        |word: &[(String, Style)]| -> usize { word.iter().map(|(part, _)| part.width()).sum() };
    let prefix_w = MARKER.width() + PREFIX.width();
    let full = prefix_w
        + words.iter().map(|word| word_width(word)).sum::<usize>()
        + words.len().saturating_sub(1);
    let limit = usize::from(width);
    let room = match full > limit {
        true => limit - ELLIPSIS.width(),
        false => limit,
    };
    let mut spans = vec![
        Span::styled(MARKER, code_style),
        Span::styled(PREFIX, body_style.add_modifier(Modifier::BOLD)),
    ];
    let mut used = prefix_w;
    for (i, word) in words.into_iter().enumerate() {
        let need = word_width(&word) + usize::from(i > 0);
        if used + need > room {
            push_span(&mut spans, ELLIPSIS, body_style);
            break;
        }
        if i > 0 {
            push_span(&mut spans, " ", body_style);
        }
        for (part, style) in word {
            push_span(&mut spans, &part, style);
        }
        used += need;
    }
    Some(Line::from(spans))
}

/// Split `text` into space-separated words, keeping backticked spans atomic and adjacent punctuation glued.
fn tokenize_words(text: &str, body_style: Style, code_style: Style) -> Vec<Vec<(String, Style)>> {
    let mut words: Vec<Vec<(String, Style)>> = Vec::new();
    let mut current: Vec<(String, Style)> = Vec::new();
    let mut buf = String::new();
    let mut in_code = false;
    let flush_part = |buf: &mut String, current: &mut Vec<(String, Style)>, style: Style| {
        if !buf.is_empty() {
            current.push((std::mem::take(buf), style));
        }
    };
    for ch in text.chars() {
        if ch == '`' {
            let style = if in_code { code_style } else { body_style };
            flush_part(&mut buf, &mut current, style);
            in_code = !in_code;
            continue;
        }
        if !in_code && ch.is_whitespace() {
            flush_part(&mut buf, &mut current, body_style);
            if !current.is_empty() {
                words.push(std::mem::take(&mut current));
            }
            continue;
        }
        buf.push(ch);
    }
    let style = if in_code { code_style } else { body_style };
    flush_part(&mut buf, &mut current, style);
    if !current.is_empty() {
        words.push(current);
    }
    words
}

fn push_span(line: &mut Vec<Span<'static>>, text: &str, style: Style) {
    if let Some(last) = line.last_mut().filter(|span| span.style == style) {
        let mut combined = last.content.as_ref().to_owned();
        combined.push_str(text);
        last.content = combined.into();
    } else {
        line.push(Span::styled(text.to_owned(), style));
    }
}
