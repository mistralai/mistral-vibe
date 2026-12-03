//! Soft and hard wrapping of composer lines into visual row byte ranges.

use std::collections::VecDeque;

use super::super::tab_cells::{cells, cells_width};
use super::Range;

#[derive(Clone, Copy)]
struct Glyph {
    start: usize,
    end: usize,
    width: u16,
    column: usize,
    whitespace: bool,
}

pub(super) fn wrapped_ranges(text: &str, width: u16) -> Vec<Range> {
    let glyphs = cells(text, 0).map(|cell| Glyph {
        start: cell.byte,
        end: cell.byte + cell.symbol.len(),
        width: cell.width as u16,
        column: cell.column,
        whitespace: cell.symbol.chars().all(char::is_whitespace),
    });
    let mut rows = Vec::new();
    let mut line: Vec<Glyph> = Vec::new();
    let mut word: Vec<Glyph> = Vec::new();
    let mut whitespace: VecDeque<Glyph> = VecDeque::new();
    let (mut line_width, mut word_width, mut whitespace_width) = (0, 0, 0);
    let mut non_whitespace_previous = false;
    // Whitespace at a soft wrap hangs, hidden, unless nothing but whitespace follows it.
    let mut hung: Vec<Glyph> = Vec::new();
    for glyph in glyphs {
        if glyph.width > width {
            hung.clear();
            continue;
        }
        if !glyph.whitespace {
            hung.clear();
        } else if !hung.is_empty() && line.is_empty() && word.is_empty() && whitespace.is_empty() {
            hung.push(glyph);
            continue;
        }
        let word_found = non_whitespace_previous && glyph.whitespace;
        let word_overflow = line.is_empty() && word_width + whitespace_width + glyph.width > width;
        if word_found || word_overflow {
            line.extend(whitespace.drain(..));
            line_width += whitespace_width;
            line.append(&mut word);
            line_width += word_width;
            whitespace_width = 0;
            word_width = 0;
        }
        if line_width >= width
            || (glyph.width > 0 && line_width + whitespace_width + word_width + glyph.width > width)
        {
            if glyph.whitespace {
                // Spaces that fit stay on the row; only the overflowing one moves down.
                line.extend(whitespace.drain(..));
            }
            push_range(&mut rows, &line, (glyph.start, glyph.column));
            line.clear();
            line_width = 0;
            whitespace_width = 0;
            if glyph.whitespace {
                hung.push(glyph);
                continue;
            }
            whitespace.clear();
        }
        if glyph.whitespace {
            whitespace_width += glyph.width;
            whitespace.push_back(glyph);
        } else {
            word_width += glyph.width;
            word.push(glyph);
        }
        non_whitespace_previous = !glyph.whitespace;
    }
    line.extend(whitespace);
    line.append(&mut word);
    if !line.is_empty() {
        push_range(&mut rows, &line, (text.len(), 0));
    }
    push_tail(&mut rows, &hung, text, width);
    rows
}

pub(super) fn hard_wrapped_ranges(text: &str, width: u16) -> Vec<Range> {
    let mut rows = Vec::new();
    let (mut start, mut column, mut used) = (0, 0, 0);
    for cell in cells(text, 0) {
        let symbol_width = cell.width as u16;
        if cell.byte > start && used + symbol_width > width {
            rows.push((start, cell.byte, column));
            start = cell.byte;
            column += usize::from(used);
            used = 0;
        }
        used += symbol_width;
    }
    rows.push((start, text.len(), column));
    rows
}

pub(super) fn rows_with(body: &str, rows: impl Fn(&str) -> Vec<Range>) -> Vec<Range> {
    let mut visual = Vec::new();
    let mut body_start = 0;
    for text in body.split('\n') {
        visual.extend(
            rows(text)
                .into_iter()
                .map(|(start, end, column)| (body_start + start, body_start + end, column)),
        );
        body_start += text.len() + 1;
    }
    visual
}

/// Whether `row` is the empty row after a full one, which only holds the caret.
pub(super) fn caret_only(rows: &[Range], row: usize) -> bool {
    let (start, end, _) = rows[row];
    start == end && row > 0 && rows[row - 1].1 == start
}

fn push_range(rows: &mut Vec<Range>, glyphs: &[Glyph], (byte, column): (usize, usize)) {
    rows.push(
        glyphs
            .first()
            .zip(glyphs.last())
            .map_or((byte, byte, column), |(first, last)| {
                (first.start, last.end, first.column)
            }),
    );
}

/// Push the trailing whitespace `hung` at a wrap as rows, then the caret's row if the last is full.
fn push_tail(rows: &mut Vec<Range>, hung: &[Glyph], text: &str, width: u16) {
    // Trailing whitespace stays visible, so each space moves the caret.
    let (mut first, mut used) = (0, 0);
    for (index, glyph) in hung.iter().enumerate() {
        if index > first && used + glyph.width > width {
            push_range(rows, &hung[first..index], (text.len(), 0));
            (first, used) = (index, 0);
        }
        used += glyph.width;
    }
    if first < hung.len() {
        push_range(rows, &hung[first..], (text.len(), 0));
    }
    let full = rows.last().is_some_and(|&(start, end, column)| {
        cells_width(&text[start..end], column) >= usize::from(width)
    });
    if rows.is_empty() || full {
        rows.push((text.len(), text.len(), 0));
    }
}
