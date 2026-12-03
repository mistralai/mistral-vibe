//! User tip rendering in the loading area: muted `Tip:` line with highlighted inline code spans.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::{feedback_bar, loading, narrator, notice, theme};
use crate::app::{App, Status};
use crate::focus::Focus;
use crate::user_hints::{ActiveTip, Kind};

/// Minimum terminal columns needed to render a tip cleanly.
pub const MIN_TIP_WIDTH: u16 = 32;
/// Minimum screen height needed before reserving rows for a tip.
pub const MIN_SCREEN_HEIGHT: u16 = 12;
/// Maximum wrapped rows a tip may take; wider tips on cramped terminals are omitted.
const MAX_TIP_ROWS: usize = 2;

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
pub fn visible(app: &App, width: u16, screen_height: u16) -> Option<ActiveTip> {
    if !app.user_hints.enabled() || width < MIN_TIP_WIDTH || screen_height < MIN_SCREEN_HEIGHT {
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
            if !matches!(app.session.status, Status::Generating { .. }) {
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

/// Wrapped lines for the visible tip, or empty when hidden or too wide for `MAX_TIP_ROWS`.
pub fn lines(app: &App, width: u16, screen_height: u16) -> Vec<Line<'static>> {
    let Some(tip) = visible(app, width, screen_height) else {
        return Vec::new();
    };
    wrap_tip(tip.text, width)
}

/// Rows the visible tip takes (0, 1, or 2).
pub fn rows(app: &App, width: u16, screen_height: u16) -> u16 {
    lines(app, width, screen_height).len() as u16
}

/// Paint `lines` into `area` and count tip exposure.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect, lines: Vec<Line<'static>>) {
    if lines.is_empty() || area.height == 0 || area.width == 0 {
        return;
    }
    for (y, line) in (area.y..area.bottom()).zip(lines) {
        f.render_widget(
            line,
            Rect {
                y,
                height: 1,
                ..area
            },
        );
    }
    app.user_hints.mark_rendered();
}

/// Styled word-wrapped `Tip:` lines; empty when `text` cannot fit in `MAX_TIP_ROWS` at `width`.
pub fn wrap_tip(text: &str, width: u16) -> Vec<Line<'static>> {
    const PREFIX: &str = "Tip: ";
    let limit = usize::from(width);
    let prefix_w = PREFIX.width();
    let cont_indent = " ".repeat(prefix_w);
    if prefix_w >= limit {
        return Vec::new();
    }
    let body_style = theme::muted_style();
    let label_style = body_style.add_modifier(Modifier::BOLD);
    let code_style = theme::text(theme::secondary());
    let words = tokenize_words(text, body_style, code_style);

    let mut out: Vec<Vec<Span<'static>>> = vec![vec![Span::styled(PREFIX, label_style)]];
    let mut used = prefix_w;
    for word in words {
        let word_w: usize = word.iter().map(|(part, _)| part.width()).sum();
        let leading_space = used > prefix_w;
        let need = word_w + usize::from(leading_space);
        if used + need <= limit {
            let line = out.last_mut().expect("non-empty");
            if leading_space {
                push_span(line, " ", body_style);
                used += 1;
            }
            for (part, style) in word {
                push_span(line, &part, style);
            }
            used += word_w;
            continue;
        }
        if out.len() >= MAX_TIP_ROWS || prefix_w + word_w > limit {
            return Vec::new();
        }
        let mut next = vec![Span::raw(cont_indent.clone())];
        for (part, style) in word {
            push_span(&mut next, &part, style);
        }
        out.push(next);
        used = prefix_w + word_w;
    }
    out.into_iter().map(Line::from).collect()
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
