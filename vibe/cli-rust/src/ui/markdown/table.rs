//! Pipe tables: a grid with a `keyline` border.

use std::sync::Arc;

use pulldown_cmark::Alignment;
use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::text::Line;

use super::text::{cell_width, merge, pad, pad_line, wrap_chars};
use super::{Out, Sc, TableCell, TableCellSpan};
use crate::ui::theme;

/// Render a table `body` columns wide, `pad` columns in, with a keyline rule between every grid row.
pub(super) fn render_table(
    headers: &[Vec<Sc>],
    rows: &[Vec<Vec<Sc>>],
    alignments: &[Alignment],
    body: usize,
    pad: usize,
    out: &mut Out,
) {
    if headers.is_empty() {
        return;
    }
    let widths = super::table_layout::column_widths(headers, rows, body);
    out.lines.push(rule('┌', '┬', '┐', &widths, pad));
    render_row(headers, &widths, alignments, 0, pad, out);
    for (index, r) in rows.iter().enumerate() {
        out.lines.push(rule('├', '┼', '┤', &widths, pad));
        render_row(r, &widths, alignments, index + 1, pad, out);
    }
    out.lines.push(rule('└', '┴', '┘', &widths, pad));
}

/// A border rule: `left`, then `fill` runs joined by `mid`, closed by `right`.
fn rule(left: char, mid: char, right: char, widths: &[usize], pad: usize) -> Line<'static> {
    let mut cells: Vec<Sc> = vec![(left, border(), None)];
    for (i, &w) in widths.iter().enumerate() {
        cells.extend(std::iter::repeat_n(('─', border(), None), w));
        cells.push((
            if i + 1 == widths.len() { right } else { mid },
            border(),
            None,
        ));
    }
    pad_line(merge(&cells), pad)
}

#[derive(Default)]
struct CellLine {
    content: Vec<Sc>,
    width: usize,
    leading: usize,
}

impl CellLine {
    fn new(content: Vec<Sc>, region: usize, alignment: Alignment) -> Self {
        let width = cell_width(&content);
        let spare = region.saturating_sub(width);
        let leading = match alignment {
            Alignment::None | Alignment::Left => 0,
            Alignment::Center => spare / 2,
            Alignment::Right => spare,
        };
        Self {
            content,
            width,
            leading,
        }
    }
}

/// A logical row: equally tall wrapped cells with one column of horizontal padding.
fn render_row(
    cells: &[Vec<Sc>],
    widths: &[usize],
    alignments: &[Alignment],
    row: usize,
    pad: usize,
    out: &mut Out,
) {
    let empty = Vec::new();
    let fill = if row == 0 {
        theme::md_table_header()
    } else {
        Style::default()
    };
    let wrapped: Vec<Vec<CellLine>> = widths
        .iter()
        .enumerate()
        .map(|(column, width)| {
            let region = width.saturating_sub(2);
            if region == 0 {
                return vec![CellLine::default()];
            }
            let alignment = alignments.get(column).copied().unwrap_or(Alignment::None);
            wrap_chars(cells.get(column).unwrap_or(&empty), region)
                .into_iter()
                .map(|content| CellLine::new(content, region, alignment))
                .collect()
        })
        .collect();
    let height = wrapped.iter().map(Vec::len).max().unwrap_or(1);
    let y = out.lines.len() as u16;
    let mut x = pad + 1;
    for (column, (&width, lines)) in widths.iter().zip(&wrapped).enumerate() {
        let text: Arc<str> = cells
            .get(column)
            .unwrap_or(&empty)
            .iter()
            .map(|sc| sc.0)
            .collect::<String>()
            .into();
        let spans = cell_spans(lines, cells.get(column).unwrap_or(&empty), x, y);
        out.cells.push(TableCell {
            table: out.table,
            row,
            column,
            area: Rect::new(x as u16, y, width as u16, height as u16),
            spans,
            text,
        });
        x += width + 1;
    }
    let blank = CellLine::default();
    for line in 0..height {
        let mut rendered: Vec<Sc> = vec![('│', border(), None)];
        for (&width, lines) in widths.iter().zip(&wrapped) {
            let region = width.saturating_sub(2);
            let cell = lines.get(line).unwrap_or(&blank);
            if width > 0 {
                rendered.push((' ', Style::default(), None));
            }
            rendered.extend(std::iter::repeat_n((' ', fill, None), cell.leading));
            rendered.extend_from_slice(&cell.content);
            for _ in cell.leading + cell.width..region {
                rendered.push((' ', fill, None));
            }
            if width > 1 {
                rendered.push((' ', Style::default(), None));
            }
            rendered.push(('│', border(), None));
        }
        out.lines.push_row(vec![self::pad(pad)], &rendered);
    }
}

fn cell_spans(lines: &[CellLine], text: &[Sc], x: usize, y: u16) -> Vec<TableCellSpan> {
    let mut text_offset = 0;
    lines
        .iter()
        .enumerate()
        .filter_map(|(line, cell)| {
            let content = &cell.content;
            while text_offset < text.len()
                && text[text_offset].0 == ' '
                && content.first() != Some(&text[text_offset])
            {
                text_offset += 1;
            }
            if content.is_empty() {
                return None;
            }
            let text_start = text_offset;
            text_offset += content.len();
            let span = TableCellSpan {
                y: y + line as u16,
                x0: (x + cell.leading + 1) as u16,
                x1: (x + cell.leading + cell.width) as u16,
                text_start,
                text_end: text_offset,
            };
            while text_offset < text.len() && text[text_offset].0 == ' ' {
                text_offset += 1;
            }
            Some(span)
        })
        .collect()
}

fn border() -> Style {
    theme::md_keyline()
}
