//! Map normalized search matches onto rendered visual rows (handling soft-wrap folds and unwrapped paragraphs).

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::text::Line;
use ratatui::widgets::{Paragraph, Widget, Wrap};
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

use crate::selection::{fold, Fold};
use crate::transcript_search::normalize::find_matches;

/// Visual cell spans `(visual_row, col, width)` for each match in an entry's rendered lines.
pub(super) type CellSpans = Vec<(usize, u16, u16)>;

/// Locate every normalized match in `lines` after skipping `skip` prepended header rows.
pub(super) fn find_rendered_matches(
    lines: &[Line<'static>],
    folds: &[Option<Fold>],
    skip: usize,
    prewrapped: bool,
    width: u16,
    needle: &str,
) -> Vec<CellSpans> {
    if prewrapped {
        find_prewrapped(lines, folds, skip, needle)
    } else {
        find_unwrapped(lines, skip, width.max(1), needle)
    }
}

/// Match across soft-wrapped prewrapped rows rejoined using their `Fold` metadata.
fn find_prewrapped(
    lines: &[Line<'static>],
    folds: &[Option<Fold>],
    skip: usize,
    needle: &str,
) -> Vec<CellSpans> {
    let mut out = Vec::new();
    let mut row = skip.min(lines.len());
    while row < lines.len() {
        let mut text = String::new();
        let mut cells: Vec<(usize, usize, usize, u16, u16)> = Vec::new();
        let first = row;
        loop {
            let fold = folds.get(row).copied().flatten();
            let hang = if row > first {
                fold.map_or(0, |f| f.hang)
            } else {
                0
            };
            if row > first {
                trim_trailing_spaces(&mut text, &mut cells);
                for _ in 0..fold.map_or(0, |f| f.gap) {
                    text.push(' ');
                }
            }
            append_line_cells(&lines[row], row, hang, &mut text, &mut cells);
            row += 1;
            let continues =
                row < lines.len() && folds.get(row).copied().flatten().is_some_and(|f| !f.breaks);
            if !continues {
                break;
            }
        }
        collect_spans(&text, &cells, needle, &mut out);
    }
    out
}

/// Match across Paragraph-wrapped rows for non-prewrapped entries (e.g. local notices, interrupts).
fn find_unwrapped(
    lines: &[Line<'static>],
    skip: usize,
    width: u16,
    needle: &str,
) -> Vec<CellSpans> {
    let mut out = Vec::new();
    let mut row_base = 0usize;
    for (idx, line) in lines.iter().enumerate() {
        let paragraph = Paragraph::new(vec![line.clone()]).wrap(Wrap { trim: false });
        let height = paragraph.line_count(width).max(1);
        if idx < skip {
            row_base += height;
            continue;
        }
        let plain: String = line.spans.iter().map(|s| s.content.as_ref()).collect();
        if find_matches(&plain, needle).is_empty() {
            row_base += height;
            continue;
        }
        let area = Rect::new(0, 0, width, u16::try_from(height).unwrap_or(u16::MAX));
        let mut scratch = Buffer::empty(area);
        paragraph.render(area, &mut scratch);
        let row_texts: Vec<String> = (0..area.height)
            .map(|y| read_scratch_row(&scratch, width, y).0)
            .collect();
        let gaps = fold::gaps(&plain, &row_texts);
        let mut text = String::new();
        let mut cells: Vec<(usize, usize, usize, u16, u16)> = Vec::new();
        for (dr, gap) in gaps.into_iter().enumerate() {
            if dr > 0 {
                trim_trailing_spaces(&mut text, &mut cells);
                for _ in 0..gap.unwrap_or(0) {
                    text.push(' ');
                }
            }
            let (_, row_cells) = read_scratch_row(&scratch, width, dr as u16);
            for (sym, col, w) in row_cells {
                let b_start = text.len();
                text.push_str(&sym);
                cells.push((b_start, text.len(), row_base + dr, col, w));
            }
        }
        collect_spans(&text, &cells, needle, &mut out);
        row_base += height;
    }
    out
}

fn append_line_cells(
    line: &Line<'static>,
    row: usize,
    skip_cols: u16,
    text: &mut String,
    cells: &mut Vec<(usize, usize, usize, u16, u16)>,
) {
    let mut col = 0u16;
    for span in &line.spans {
        for grapheme in span.content.graphemes(true) {
            let w = grapheme.width() as u16;
            if col >= skip_cols {
                let start = text.len();
                text.push_str(grapheme);
                cells.push((start, text.len(), row, col, w.max(1)));
            }
            col = col.saturating_add(w);
        }
    }
}

fn trim_trailing_spaces(text: &mut String, cells: &mut Vec<(usize, usize, usize, u16, u16)>) {
    while text.ends_with(' ') {
        text.pop();
        while cells.last().is_some_and(|c| c.0 >= text.len()) {
            cells.pop();
        }
    }
}

fn read_scratch_row(buffer: &Buffer, width: u16, y: u16) -> (String, Vec<(String, u16, u16)>) {
    let mut row_text = String::new();
    let mut row_cells = Vec::new();
    let mut x = 0u16;
    while x < width {
        let sym = buffer[(x, y)].symbol();
        let w = sym.width().max(1) as u16;
        row_text.push_str(sym);
        row_cells.push((sym.to_owned(), x, w));
        x = x.saturating_add(w);
    }
    while row_text.ends_with(' ') {
        row_text.pop();
        row_cells.pop();
    }
    (row_text, row_cells)
}

fn collect_spans(
    text: &str,
    cells: &[(usize, usize, usize, u16, u16)],
    needle: &str,
    out: &mut Vec<CellSpans>,
) {
    for (start, end) in find_matches(text, needle) {
        let mut spans = Vec::new();
        for &(b_start, b_end, row, col, w) in cells {
            if b_end <= start {
                continue;
            }
            if b_start >= end {
                break;
            }
            spans.push((row, col, w));
        }
        out.push(spans);
    }
}
