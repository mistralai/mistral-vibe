//! Chat input: the editable prompt with a `>` marker and top/bottom borders.

use ratatui::layout::{Alignment, Position, Rect};
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Borders, Paragraph};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::composer_layout::{ComposerLayout, Row};
use super::composer_title;
use super::tab_cells::{cells, cells_width};
use super::theme;
use crate::agents;
use crate::app::{App, Status};
use crate::mentions::Mention;

/// The empty composer's placeholder while a message would steer an agent that only waits.
const STEER_PLACEHOLDER: &str = "Send a message to steer";
/// The empty composer's placeholder while a `/btw` box has the keyboard: the way back, so no click is needed.
static BTW_PLACEHOLDER: std::sync::LazyLock<String> =
    std::sync::LazyLock::new(|| format!("{} to leave btw", crate::hints::key::ESC));

/// Draw the chat input, returning the caret's screen cell while it is in view and takes keys.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) -> Option<Position> {
    let title = composer_title::title(app, area.width);
    composer_title::place_model(app, area, &title);
    let caret = draw_box(app, f, area, title.line);
    let hovered = app.view.mouse_position;
    if hovered.is_some_and(|at| composer_title::model_at(app, at)) {
        super::list_hover::paint_button(f.buffer_mut(), app.view.model_area);
    }
    if hovered.is_some_and(|at| composer_title::mode_at(app, at)) {
        super::list_hover::paint_button(f.buffer_mut(), app.view.mode_area);
    }
    paint_focused(app, f);
    caret
}

/// The composer title target navigation mode is on, as a button.
fn paint_focused(app: &App, f: &mut Frame) {
    use crate::rail::nav::{self, Chrome};
    if let Some(chrome @ (Chrome::Model | Chrome::Thinking | Chrome::Mode)) = nav::focused(app) {
        super::list_hover::paint_button(f.buffer_mut(), nav::area(app, chrome));
    }
}

fn draw_box(app: &App, f: &mut Frame, area: Rect, title: Line<'static>) -> Option<Position> {
    // The chat input is usable as soon as the cached startup config is shown; it
    // buffers input locally while the app server is still loading (`Starting`),
    // so the caret and normal text show throughout. Only a failed start stays inert.
    let editable = !matches!(app.session.status, Status::Failed);
    // Queue selection locks the input read-only and hides the caret (ADR 0013),
    // but leaves the draft it holds styled like ordinary input.
    let selecting = app.queue.selected.is_some() && !app.queue.editing;
    let border = theme::border_style();
    // Like vim, Normal mode is unlabelled; Insert and Visual modes mirror the agent title's corner.
    let inserting = crate::vim::inserting(app);
    let vim_mode = match crate::vim::mode_label(app) {
        Some(label) => Line::from(vec![
            Span::styled("─", border),
            Span::styled(label, theme::text(theme::foreground())),
        ]),
        None => Line::default(),
    };
    let block = Block::default()
        .borders(Borders::TOP | Borders::BOTTOM)
        .border_style(border)
        .title(title)
        .title_bottom(vim_mode.left_aligned())
        .title_bottom(composer_title::bottom_hint(app))
        .title_alignment(Alignment::Right);

    // A slow agent switch, then recording, replace the prompt marker with their own glyph.
    let cursor = crate::vim::caret(app);
    let marker = match agents::spinner_glyph(app).or_else(|| super::recording_indicator::glyph(app))
    {
        Some(glyph) => format!("{glyph} "),
        None => app.chat_input.mode.marker().to_owned(),
    };
    let body = app.chat_input.input.as_str();
    let body_off = cursor;
    // A picker-first startup drops typed keys: a muted marker and no caret say so.
    let ignoring = crate::startup_input::ignores_input(app);
    let prompt_style = match ignoring {
        true => theme::muted_style().add_modifier(Modifier::BOLD),
        false => theme::text(theme::ORANGE).add_modifier(Modifier::BOLD),
    };
    let input_style = if editable {
        theme::text(theme::foreground())
    } else {
        theme::muted_style()
    };
    // While searching, the bottom bar owns the caret and the composer previews the match.
    let owns_keys = editable
        && !app.side_question.typing
        && !selecting
        && !ignoring
        && !app.subagents.list.focused
        && !app.rail.focused
        && app.reverse_search.is_none();
    let caret_on = owns_keys && app.main_input_cursor_on();
    // Vim Insert mode shows the terminal's bar cursor instead of a painted block.
    let bar = inserting && crate::input::composer_owns_key(app);
    let caret = caret_on.then_some(body_off).filter(|_| !bar);
    let sel = crate::input::selected_input_range(app);
    let prefix = app.chat_input.mode.prefix();
    // Only an empty composer taking keys, without a command prefix, sends a steer.
    let steer =
        owns_keys && prefix.is_none() && body.is_empty() && crate::background_work::steerable(app);
    let hint = crate::commands::argument_hint(prefix, body)
        .map(|h| (h, theme::muted_style()))
        .or(steer.then(|| (STEER_PLACEHOLDER, theme::placeholder_style())))
        .or((app.side_question.typing && body.is_empty())
            .then(|| (BTW_PLACEHOLDER.as_str(), theme::placeholder_style())));
    let mentions = app.chat_input.mentions.spans(body);
    let mention_style = if editable {
        theme::text(theme::text_primary())
    } else {
        input_style
    };
    let found = super::reverse_search::found(app);

    // A pasted block keeps its line breaks: the marker leads the first row and
    // continuation rows align under the text with a two-space gutter.
    let layout = ComposerLayout::new(body, &marker, body_off, area.width);
    // When the chat input has grown to its cap and the caret is below the visible
    // content rows, scroll so the caret line stays in view at the bottom.
    let content_h = area.height.saturating_sub(2) as usize;
    let max_scroll = layout.height().saturating_sub(content_h as u16);
    let scroll = app
        .chat_input
        .scroll
        .unwrap_or_else(|| layout.scroll(content_h))
        .min(max_scroll);
    // Only the rows in view are styled: a long draft costs no more than a short one.
    let lines: Vec<Line> = layout
        .rows()
        .skip(scroll as usize)
        .take(content_h)
        .map(|row| {
            let gutter = if row.index == 0 {
                Span::styled(marker.clone(), prompt_style)
            } else {
                Span::raw("  ")
            };
            let caret_col = caret.and_then(|_| layout.caret_in(row));
            // Selection overlap with this line, clamped to line-local columns.
            let line_sel = sel.and_then(|(lo, hi)| {
                (lo < row.end() && hi > row.start).then(|| {
                    let a = lo.max(row.start);
                    let b = hi.min(row.end());
                    (a - row.start, b - row.start)
                })
            });
            let styles = BodyStyles {
                input: input_style,
                mention: mention_style,
                mentions: row_mentions(mentions, row),
                found: row_mentions(&found, row),
            };
            let row_hint = hint.filter(|_| row.index + 1 == usize::from(layout.height()));
            render_body_line(gutter, row, line_sel, caret_col, &styles, row_hint)
        })
        .collect();
    let cursor_line_bg = theme::input_cursor_line_bg();
    let cursor_row = layout.caret_row();
    let caret_y = (cursor_row >= scroll as usize && cursor_row < scroll as usize + content_h)
        .then(|| area.y + 1 + (cursor_row - scroll as usize) as u16)
        .filter(|_| owns_keys);
    let line_lit = app.view.app_focus && cursor_line_bg != theme::background();
    if let Some(y) = caret_y.filter(|_| line_lit) {
        let row = Rect::new(area.x + 2, y, area.width.saturating_sub(2), 1);
        f.buffer_mut().set_style(
            row,
            Style::default().fg(theme::foreground()).bg(cursor_line_bg),
        );
    }
    let caret_cell = caret_y.and_then(|y| caret_position(&layout, cursor_row, &marker, area.x, y));
    let para = Paragraph::new(lines).block(block);
    f.render_widget(para, area);
    if let Some(cell) = caret_cell.filter(|_| bar && caret_on) {
        f.set_cursor_position(cell);
    }
    if scroll > 0 && area.height > 2 {
        f.buffer_mut()
            .set_string(area.x, area.y + 1, marker, prompt_style);
    }
    caret_cell
}

/// Screen cell of the caret on visual row `index`, drawn at screen row `y`, whatever the blink phase.
fn caret_position(
    layout: &ComposerLayout,
    index: usize,
    marker: &str,
    x: u16,
    y: u16,
) -> Option<Position> {
    let row = layout.rows().nth(index)?;
    let gutter = if row.index == 0 { marker.width() } else { 2 };
    let column = gutter + cells_width(&row.text[..layout.caret_in(row)?], row.column);
    Some(Position::new(x.saturating_add(column as u16), y))
}

/// Rows of an input box drawn inside the transcript, laid out like the composer; `caret` is a byte offset while it has the keyboard.
pub(crate) fn inline_rows(
    text: &str,
    caret: Option<usize>,
    width: u16,
    placeholder: &'static str,
) -> Vec<Line<'static>> {
    const MARKER: &str = "> ";
    let layout = ComposerLayout::new(text, MARKER, caret.unwrap_or(text.len()), width);
    let prompt = theme::text(theme::ORANGE).add_modifier(Modifier::BOLD);
    let input = theme::text(theme::foreground());
    let hint = text
        .is_empty()
        .then(|| (placeholder, theme::placeholder_style()));
    layout
        .rows()
        .map(|row| {
            let gutter = match row.index {
                0 => Span::styled(MARKER, prompt),
                _ => Span::raw("  "),
            };
            let styles = BodyStyles {
                input,
                mention: input,
                mentions: Vec::new(),
                found: Vec::new(),
            };
            let caret = caret.and_then(|_| layout.caret_in(row));
            let row_hint = hint.filter(|_| row.index + 1 == usize::from(layout.height()));
            render_body_line(gutter, row, None, caret, &styles, row_hint)
        })
        .collect()
}

pub(crate) fn composer_layout(app: &App, width: u16) -> ComposerLayout<'_> {
    let cursor = crate::vim::caret(app);
    ComposerLayout::new(
        &app.chat_input.input,
        app.chat_input.mode.marker(),
        cursor,
        width,
    )
}

/// Current hidden composer viewport top row, clamped to the rendered content.
pub fn scroll(app: &App, width: u16, viewport_rows: usize) -> u16 {
    let layout = composer_layout(app, width);
    app.chat_input
        .scroll
        .unwrap_or_else(|| layout.scroll(viewport_rows))
        .min(layout.height().saturating_sub(viewport_rows as u16))
}

/// Cursor target one visible composer page above or below the current position.
pub fn page_cursor(app: &App, down: bool) -> usize {
    let layout = composer_layout(app, app.view.input_area.width);
    let rows = app.view.input_area.height.saturating_sub(2).max(1) as usize;
    layout.page_cursor(rows, down)
}

/// Move vertically through visual rows, returning `(target, column, moved)`.
/// Normal mode passes over caret-only rows.
pub fn vertical_move(app: &App, down: bool) -> (usize, usize, bool) {
    let layout = composer_layout(app, app.view.input_area.width);
    let chat = &app.chat_input;
    let column = chat
        .vertical_column
        .filter(|kept| kept.cursor == chat.cursor && kept.input_len == chat.input.len())
        .map_or_else(|| layout.column(), |kept| kept.column);
    let (target, moved) = layout.vertical_move(down, Some(column), crate::vim::normal_caret(app));
    (target, column, moved)
}

/// Move vertically through visual rows, returning the input offset and whether another row existed.
pub fn vertical_cursor(app: &App, down: bool) -> (usize, bool) {
    let (target, _, moved) = vertical_move(app, down);
    (target, moved)
}

/// Base text styles for one row: plain input, and accepted mentions as row-local byte ranges.
struct BodyStyles {
    input: Style,
    mention: Style,
    mentions: Vec<(usize, usize)>,
    found: Vec<(usize, usize)>,
}

impl BodyStyles {
    fn at(&self, byte: usize) -> Style {
        let inside = |ranges: &[_]| ranges.iter().any(|&(lo, hi)| lo <= byte && byte < hi);
        let base = [self.input, self.mention][usize::from(inside(&self.mentions))];
        super::reverse_search::style(base, inside(&self.found))
    }
}

/// Mentions overlapping `row`, clamped to row-local byte ranges.
fn row_mentions(mentions: &[Mention], row: Row<'_>) -> Vec<(usize, usize)> {
    mentions
        .iter()
        .filter(|mention| mention.start < row.end() && mention.end > row.start)
        .map(|mention| {
            (
                mention.start.max(row.start) - row.start,
                mention.end.min(row.end()) - row.start,
            )
        })
        .collect()
}

/// Build one chat input row: base text, the selection range reversed, and the caret
/// cell as a solid block (trailing when the caret is at the line end). `sel` and
/// `caret` are byte columns within the row. Adjacent graphemes sharing a style are
/// coalesced into one span; a tab draws as spaces up to its stop. `hint` trails the text in its style.
fn render_body_line(
    gutter: Span<'static>,
    row: Row<'_>,
    sel: Option<(usize, usize)>,
    caret: Option<usize>,
    styles: &BodyStyles,
    hint: Option<(&'static str, Style)>,
) -> Line<'static> {
    let input_style = styles.input;
    let mut spans = vec![gutter];
    let text = row.text;
    if text.is_empty() {
        // A word joiner is invisible but not Ratatui-wrappable whitespace.
        spans.push(Span::raw("\u{2060}"));
    }
    let mut buf = String::new();
    let mut buf_style: Option<Style> = None;
    for cell in cells(text, row.column) {
        let b = cell.byte;
        let in_sel = sel.is_some_and(|(lo, hi)| b >= lo && b < hi);
        let on_caret = caret.is_some_and(|c| b <= c && c < b + cell.symbol.len());
        let style = match on_caret || in_sel {
            true => super::text_cell::style(input_style, on_caret, in_sel),
            false => styles.at(b),
        };
        if buf_style != Some(style) {
            if let Some(s) = buf_style {
                spans.push(Span::styled(std::mem::take(&mut buf), s));
            }
            buf_style = Some(style);
        }
        buf.push_str(cell.shown());
    }
    if let Some(s) = buf_style {
        spans.push(Span::styled(buf, s));
    }
    // Caret at the line end: a block on the trailing cell, or on the hint's first char.
    let (mut hint, hint_style) = hint.unwrap_or(("", theme::muted_style()));
    if caret.is_some_and(|c| c >= text.len()) {
        let split = hint.chars().next().map_or(0, char::len_utf8);
        let cell = if split == 0 { " " } else { &hint[..split] };
        spans.push(Span::styled(
            cell,
            super::text_cell::style(input_style, true, false),
        ));
        hint = &hint[split..];
    }
    if !hint.is_empty() {
        spans.push(Span::styled(hint, hint_style));
    }
    Line::from(spans)
}
