//! Conversation search rail window: search input row and scrollable match previews.

use ratatui::layout::Rect;
use ratatui::style::Modifier;
use ratatui::text::{Line, Span};
use ratatui::Frame;
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

use super::{list_cursor, scrollbar, search_field, theme};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::transcript_search::index::{ready_needle, MIN_QUERY_CHARS};
use crate::transcript_search::normalize::normalize_query;
use crate::transcript_search::{self, Source};

/// Fixed column width for the source tag (`assistant` = 9 chars) plus one trailing space.
const SOURCE_WIDTH: usize = 10;

/// Maximum unexpanded total height (borders included) for the search rail window on `screen_height`.
pub fn max_window_height(screen_height: u16) -> u16 {
    let min_transcript = (screen_height * 3 / 5).max(5);
    let budget = screen_height.saturating_sub(min_transcript + 3);
    (screen_height / 3).min(10).min(budget).max(3)
}

/// Content rows the search window wants, clamped to `cap` (1 row = input only on short screens).
pub fn content_rows(app: &App, cap: u16) -> u16 {
    if cap <= 1 {
        return cap;
    }
    let body = app.transcript_search.hits.len().max(1);
    let gap = u16::from(cap >= 3);
    let wanted = 1u16
        .saturating_add(gap)
        .saturating_add(u16::try_from(body).unwrap_or(u16::MAX));
    wanted.min(cap)
}

/// `Search 3/12`, `Search …`, or `Search 0 matches` on the rail window's top border.
pub fn title(app: &App) -> Vec<Span<'static>> {
    let bold = theme::text(theme::foreground()).add_modifier(Modifier::BOLD);
    let mut spans = vec![Span::styled("Search", bold)];
    if ready_needle(&app.transcript_search.search.query).is_none() {
        return spans;
    }
    let detail = if app.transcript_search.searching {
        " …".to_owned()
    } else {
        match app.transcript_search.hits.len() {
            0 => " 0 matches".to_owned(),
            n => {
                let at = app.transcript_search.list.selected().min(n - 1) + 1;
                format!(" {at}/{n}")
            }
        }
    };
    spans.push(Span::styled(detail, theme::muted_style()));
    spans
}

/// Footer hints tailored to match state: Enter accepts/jumps, Esc cancels and restores view.
pub fn hints(app: &App) -> Vec<Hint> {
    let has_hits = !app.transcript_search.hits.is_empty();
    let mut list = Vec::new();
    if has_hits {
        list.push((key::ARROWS, action::NAVIGATE));
        list.push((key::ENTER, action::JUMP));
    }
    list.push(hints::expand(app.rail.expanded));
    list.push(hints::CANCEL);
    list
}

/// Draw the scrollable match list above and the search input row pinned at the bottom.
pub fn draw(app: &mut App, f: &mut Frame, content: Rect) {
    transcript_search::sync(app);
    let target = crate::mouse::MouseTarget::TranscriptSearch;
    crate::mouse::register_region(app, content, target);
    if content.is_empty() {
        app.transcript_search.search.area = Rect::default();
        app.transcript_search.list_area = Rect::default();
        return;
    }
    let input_row = Rect {
        y: content.bottom().saturating_sub(1),
        height: 1,
        ..content
    };
    let cursor_on = app.view.cursor_on;
    let field = search_field::draw_row(
        f,
        input_row,
        &app.transcript_search.search,
        "Search conversation",
        cursor_on,
        theme::background(),
    );
    app.transcript_search.search.area = field;
    if content.height <= 1 {
        app.transcript_search.list_area = Rect::default();
        return;
    }
    let gap = u16::from(content.height >= 3);
    let body = Rect {
        y: content.y,
        height: content.height - 1 - gap,
        ..content
    };
    let normalized = normalize_query(&app.transcript_search.search.query);
    let ready = normalized.chars().count() >= MIN_QUERY_CHARS;
    let total = app.transcript_search.hits.len();
    if !ready || total == 0 {
        app.transcript_search.list_area = Rect::default();
        let message = if normalized.is_empty() {
            "Type to search the conversation"
        } else if !ready {
            "Type at least 2 characters to search"
        } else if app.transcript_search.searching {
            "Searching…"
        } else if app.view.transcript.history_before_cursor().is_some() {
            "No matches in loaded history"
        } else {
            "No matches"
        };
        let message_y = body.bottom().saturating_sub(1);
        f.buffer_mut().set_stringn(
            body.x,
            message_y,
            message,
            usize::from(body.width),
            theme::muted_style(),
        );
        return;
    }
    let scrolls = total > usize::from(body.height);
    let shown = u16::try_from(total).unwrap_or(u16::MAX).min(body.height);
    let options = Rect {
        y: body.bottom().saturating_sub(shown),
        height: shown,
        width: body.width.saturating_sub(if scrolls { 2 } else { 0 }),
        ..body
    };
    app.transcript_search.list_area = options;
    let offset = app.transcript_search.list.layout_rows(total, options);
    let selected = app.transcript_search.list.selected();
    let index = app.transcript_search.hits_index.clone();
    for (row_idx, hit_idx) in (offset..total).take(options.height.into()).enumerate() {
        let row = Rect {
            y: options.y + row_idx as u16,
            height: 1,
            ..options
        };
        let highlighted = hit_idx == selected;
        if highlighted {
            list_cursor::paint(f, row);
        }
        let hit = &app.transcript_search.hits[hit_idx];
        let (snippet, match_start, match_end) = index
            .as_deref()
            .map(|idx| idx.snippet(hit))
            .unwrap_or_default();
        let line = hit_line(
            hit.source,
            &snippet,
            (match_start, match_end),
            usize::from(row.width),
            highlighted,
        );
        f.buffer_mut().set_line(row.x, row.y, &line, row.width);
    }
    let x = body.right().saturating_sub(1);
    scrollbar::column(app, f, target, x, body, total, offset);
}

/// One preview row: fixed-width source label, then the snippet with the matched term accented.
fn hit_line(
    source: Source,
    snippet: &str,
    span: (usize, usize),
    width: usize,
    highlighted: bool,
) -> Line<'static> {
    let (text_style, dim_style) = list_cursor::styles(highlighted);
    let match_style = match highlighted {
        true => text_style.add_modifier(Modifier::BOLD | Modifier::UNDERLINED),
        false => theme::text(theme::text_accent()).add_modifier(Modifier::BOLD),
    };
    let mut spans = Vec::new();
    let snippet_budget = if width > SOURCE_WIDTH + 6 {
        let label = format!("{:<width$}", source.label(), width = SOURCE_WIDTH);
        spans.push(Span::styled(label, dim_style));
        width - SOURCE_WIDTH
    } else {
        width
    };
    let start = span.0.min(snippet.len());
    let end = span.1.min(snippet.len()).max(start);
    let (before, matched, after) = (&snippet[..start], &snippet[start..end], &snippet[end..]);
    let mut used = 0usize;
    for (part, style) in [
        (before, text_style),
        (matched, match_style),
        (after, text_style),
    ] {
        if part.is_empty() {
            continue;
        }
        if used >= snippet_budget {
            break;
        }
        let fit = take_width(part, snippet_budget - used);
        used += fit.width();
        spans.push(Span::styled(fit.to_owned(), style));
    }
    Line::from(spans)
}

fn take_width(text: &str, max_width: usize) -> &str {
    let mut width = 0usize;
    let mut end = 0usize;
    for (idx, grapheme) in text.grapheme_indices(true) {
        let g_width = grapheme.width();
        if width + g_width > max_width {
            break;
        }
        width += g_width;
        end = idx + grapheme.len();
    }
    &text[..end]
}
