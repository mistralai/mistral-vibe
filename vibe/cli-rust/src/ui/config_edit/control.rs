//! The editor's value control: a choice list, a text box, or a locked value.

use ratatui::layout::{Margin, Rect};
use ratatui::style::Style;
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Borders, Paragraph, Wrap};
use ratatui::Frame;

use super::super::{
    composer_layout::ComposerLayout, list_cursor, scrollbar, tab_cells::cells, text_cell, theme,
};
use crate::app::App;
use crate::chat_input;
use crate::config_edit::{self, ConfigEdit};
use crate::mouse::{register_region, MouseTarget};

/// A locked value's box shows at most this many rows; ↑↓ scroll the rest.
const LOCKED_ROWS: u16 = 10;
/// A list or JSON draft's box shows at most this many rows.
const MULTILINE_ROWS: u16 = 10;
/// A single-line box is no wider than this.
const INPUT_WIDTH: u16 = 60;

pub(super) fn paragraph(text: &str) -> Paragraph<'_> {
    Paragraph::new(text).wrap(Wrap { trim: false })
}

fn rows(text: &str, width: u16) -> u16 {
    paragraph(text).line_count(width).min(usize::from(u16::MAX)) as u16
}

/// The choices a writable field picks from, as the user reads them.
fn labels(edit: &ConfigEdit) -> Vec<String> {
    if !edit.field.writable {
        return Vec::new();
    }
    let field = &edit.field;
    let choices = config_edit::choices(field);
    choices
        .iter()
        .map(|choice| config_edit::choice_label(field, choice))
        .collect()
}

/// The rows the control would like, and the fewest it can do with.
pub(super) fn heights(edit: &ConfigEdit, width: u16) -> (u16, u16) {
    let labels = labels(edit);
    if !labels.is_empty() {
        let total: u16 = labels
            .iter()
            .map(|label| rows(label, width.saturating_sub(4)))
            .sum();
        return (total, total.min(3));
    }
    let inner = rows(&edit.draft, width.saturating_sub(2)).max(1);
    if !edit.field.writable {
        return (inner.min(LOCKED_ROWS) + 2, 3);
    }
    if config_edit::is_multiline(&edit.field) {
        return ((inner + 1).clamp(3, MULTILINE_ROWS) + 2, 5);
    }
    (3, 3)
}

/// Whether a locked value has more rows than its box shows at `width`.
pub(super) fn locked_overflows(edit: &ConfigEdit, width: u16) -> bool {
    !edit.field.writable && rows(&edit.draft, width.saturating_sub(2)) > LOCKED_ROWS
}

pub(super) fn draw(app: &mut App, f: &mut Frame, mut area: Rect) {
    let Some(edit) = app.config_screen.edit.as_mut() else {
        return;
    };
    let labels = labels(edit);
    if !labels.is_empty() {
        let current = config_edit::current_choice(&edit.field);
        let current = config_edit::choices(&edit.field)
            .iter()
            .position(|choice| *choice == current);
        let (total, offset) = choices(f, area, edit, &labels, current);
        register_region(app, area, MouseTarget::ConfigEditor);
        let x = area.right().saturating_sub(1);
        scrollbar::column(app, f, MouseTarget::ConfigEditor, x, area, total, offset);
        return;
    }
    let writable = edit.field.writable;
    if writable && !config_edit::is_multiline(&edit.field) {
        area.width = area.width.min(INPUT_WIDTH);
    }
    let (frame, total, offset) = input(f, area, edit, writable);
    // A writable box places the caret on a click, as the composer does; a locked one only scrolls.
    let target = match writable {
        true => MouseTarget::ConfigInput,
        false => MouseTarget::ConfigEditor,
    };
    // The whole box, its border too: the scrollbar runs down the right one.
    register_region(app, frame, target);
    // A value longer than its box gets a scrollbar on the box's right border.
    let rows = Rect {
        y: frame.y + 1,
        height: frame.height.saturating_sub(2),
        ..frame
    };
    let x = frame.right().saturating_sub(1);
    scrollbar::column(app, f, target, x, rows, total, offset);
}

/// The draft offset at `column` of visual `row` in a box `width` wide.
pub fn offset_at(draft: &str, cursor: usize, width: u16, row: usize, column: usize) -> usize {
    ComposerLayout::hard_wrapped(draft, cursor, width)
        .offset_at(row, column)
        .min(draft.len())
}

/// One row per choice (more when a label wraps): the bar on the highlight, a green `›` on the current value.
fn choices(
    f: &mut Frame,
    area: Rect,
    edit: &mut ConfigEdit,
    labels: &[String],
    current: Option<usize>,
) -> (usize, usize) {
    let full: usize = labels
        .iter()
        .map(|label| usize::from(rows(label, area.width.saturating_sub(2))))
        .sum();
    let overflows = full > usize::from(area.height);
    let width = area.width.saturating_sub(2 + 2 * u16::from(overflows));
    let heights: Vec<usize> = labels
        .iter()
        .map(|label| usize::from(rows(label, width)))
        .collect();
    let lines: Vec<_> = heights
        .iter()
        .enumerate()
        .flat_map(|(index, count)| std::iter::repeat_n(Some(index), *count))
        .collect();
    let bar_width = width + 2;
    let offset = edit.list.layout(
        &lines,
        Rect {
            width: bar_width,
            ..area
        },
    );
    let selected = edit.list.selected();
    let visible = usize::from(area.height);
    let mut row = 0;
    for (index, (label, count)) in labels.iter().zip(heights).enumerate() {
        let end = row + count;
        let (start, bottom) = (row.max(offset), end.min(offset + visible));
        if start < bottom {
            let y = area.y + (start - offset) as u16;
            let height = (bottom - start) as u16;
            let (style, _) = list_cursor::styles_on(index == selected, theme::background());
            if index == selected {
                f.buffer_mut()
                    .set_style(Rect::new(area.x, y, bar_width, height), style);
            }
            let is_current = current == Some(index);
            if start == row {
                let marker = list_cursor::marker_style(style, is_current);
                f.buffer_mut()
                    .set_string(area.x, y, list_cursor::marker(is_current), marker);
            }
            let text = paragraph(label)
                .scroll(((start - row) as u16, 0))
                .style(style);
            f.render_widget(text, Rect::new(area.x + 2, y, width, height));
        }
        row = end;
        if row >= offset + visible {
            break;
        }
    }
    (lines.len(), offset)
}

/// The draft in its box; a locked field's value shows without a caret, in a muted box.
/// Returns the box, its rows and the scroll, for the scrollbar.
fn input(
    f: &mut Frame,
    mut area: Rect,
    edit: &mut ConfigEdit,
    caret: bool,
) -> (Rect, usize, usize) {
    if !config_edit::is_multiline(&edit.field) && caret {
        area.height = area.height.min(3);
    }
    let border = if caret {
        theme::primary()
    } else {
        theme::muted()
    };
    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(Style::default().fg(border));
    let inner = area.inner(Margin::new(1, 1));
    // A box too small for its border has no inner: keep the last valid geometry for clicks.
    if !inner.is_empty() {
        edit.input_width = Some(inner.width);
        edit.text_area = inner;
    }
    f.render_widget(block, area);
    let layout = ComposerLayout::hard_wrapped(&edit.draft, edit.cursor, inner.width);
    let visible = usize::from(inner.height);
    let hidden = layout.rows().count().saturating_sub(visible);
    let offset = match caret && !edit.free_scroll {
        true => layout.viewport_top(edit.scroll, visible),
        false => edit.scroll.min(hidden),
    };
    edit.scroll = offset;
    let selected = chat_input::selection_range(&edit.draft, edit.cursor, edit.anchor);
    let selected = selected.filter(|_| caret);
    let rows = layout
        .rows()
        .skip(offset)
        .take(visible)
        .map(|row| {
            let at = layout.caret_in(row).filter(|_| caret);
            let mut spans: Vec<Span> = cells(row.text, row.column)
                .map(|cell| {
                    let byte = row.start + cell.byte;
                    let on_caret = at
                        .is_some_and(|at| (cell.byte..cell.byte + cell.symbol.len()).contains(&at));
                    let in_selection = selected.is_some_and(|(lo, hi)| (lo..hi).contains(&byte));
                    let style = text_cell::style(Style::default(), on_caret, in_selection);
                    Span::styled(cell.shown().to_owned(), style)
                })
                .collect();
            if at == Some(row.text.len()) {
                spans.push(Span::styled(
                    " ",
                    text_cell::style(Style::default(), true, false),
                ));
            }
            Line::from(spans)
        })
        .collect::<Vec<_>>();
    let text = Paragraph::new(rows).style(Style::default().fg(theme::foreground()));
    f.render_widget(text, inner);
    (area, layout.rows().count(), offset)
}

pub fn vertical_cursor(edit: &ConfigEdit, down: bool) -> usize {
    let Some(width) = edit.input_width else {
        return edit.cursor;
    };
    ComposerLayout::hard_wrapped(&edit.draft, edit.cursor, width)
        .vertical_offset(down)
        .0
}
