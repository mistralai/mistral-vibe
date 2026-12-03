//! Composer row and scroll calculations.

use std::ops::RangeBounds;

use unicode_width::UnicodeWidthStr;

use super::tab_cells::{cells, cells_width, Cell};

#[cfg(test)]
mod tests;
mod vertical;
mod wrap;

/// Visual row as `(start, end, column)`: body bytes and its logical-line column.
type Range = (usize, usize, usize);

#[derive(Clone, Copy)]
pub struct Row<'a> {
    pub index: usize,
    pub start: usize,
    pub text: &'a str,
    pub column: usize,
    final_in_line: bool,
}

impl Row<'_> {
    pub fn end(self) -> usize {
        self.start + self.text.len()
    }

    /// Row bytes in `bytes` as drawn, tabs expanded to spaces.
    pub fn shown(self, bytes: impl RangeBounds<usize>) -> String {
        cells(self.text, self.column)
            .filter(|cell| bytes.contains(&cell.byte))
            .map(Cell::shown)
            .collect()
    }
}

fn visual_position(rows: &[Range], text: &str, cursor: usize, width: u16) -> (usize, usize) {
    let row = rows
        .partition_point(|&(start, ..)| start <= cursor)
        .saturating_sub(1)
        .min(rows.len().saturating_sub(1));
    let (start, end, column) = rows[row];
    let col = cells_width(&text[start..cursor.clamp(start, end)], column);
    // A caret past a full row, or on whitespace hung at its break, starts the line's next row.
    let next_in_line = rows
        .get(row + 1)
        .is_some_and(|next| !text[end..next.0].contains('\n'));
    match next_in_line && (cursor > end || col >= usize::from(width)) {
        true => (row + 1, 0),
        false => (row, col),
    }
}

fn visual_rows(body: &str, width: u16) -> Vec<Range> {
    wrap::rows_with(body, |text| wrap::wrapped_ranges(text, width))
}

/// Text columns behind `marker`, the last column kept free as a right margin.
fn content_width(marker: &str, width: u16) -> u16 {
    width
        .saturating_sub(1)
        .saturating_sub(marker.width() as u16)
        .max(1)
}

/// Visual rows of `body` behind `marker`, like `ComposerLayout::height`, counted only up to `cap`.
pub fn capped_height(body: &str, marker: &str, width: u16, cap: u16) -> u16 {
    let width = content_width(marker, width);
    let mut rows = 0;
    for text in body.split('\n') {
        rows += wrap::wrapped_ranges(text, width).len();
        if rows >= usize::from(cap) {
            return cap;
        }
    }
    rows as u16
}

pub struct ComposerLayout<'a> {
    body: &'a str,
    cursor: usize,
    width: u16,
    visual_rows: Vec<Range>,
}

impl<'a> ComposerLayout<'a> {
    pub fn new(body: &'a str, marker: &str, cursor: usize, width: u16) -> Self {
        let width = content_width(marker, width);
        Self {
            body,
            cursor,
            width,
            visual_rows: visual_rows(body, width),
        }
    }

    pub fn hard_wrapped(body: &'a str, cursor: usize, width: u16) -> Self {
        let mut width = width.max(1);
        let mut visual_rows = wrap::rows_with(body, |text| wrap::hard_wrapped_ranges(text, width));
        let (_, cursor_column) = visual_position(&visual_rows, body, cursor, width);
        if width > 1 && cursor_column == usize::from(width) {
            width -= 1;
            visual_rows = wrap::rows_with(body, |text| wrap::hard_wrapped_ranges(text, width));
        }
        Self {
            body,
            cursor,
            width,
            visual_rows,
        }
    }

    fn row_at(&self, index: usize) -> Option<Row<'a>> {
        let &(start, end, column) = self.visual_rows.get(index)?;
        Some(Row {
            index,
            start,
            text: &self.body[start..end],
            column,
            final_in_line: end == self.body.len() || self.body.as_bytes().get(end) == Some(&b'\n'),
        })
    }

    pub fn rows(&self) -> impl DoubleEndedIterator<Item = Row<'a>> + '_ {
        (0..self.visual_rows.len())
            .map(|index| self.row_at(index).expect("row index comes from the layout"))
    }

    /// The caret's visual `(row, column)`.
    fn position(&self) -> (usize, usize) {
        visual_position(&self.visual_rows, self.body, self.cursor, self.width)
    }

    pub fn caret_in(&self, row: Row<'_>) -> Option<usize> {
        let (cursor_row, _) = self.position();
        (cursor_row == row.index).then(|| self.cursor.clamp(row.start, row.end()) - row.start)
    }

    pub fn height(&self) -> u16 {
        u16::try_from(self.visual_rows.len()).unwrap_or(u16::MAX)
    }

    pub fn scroll(&self, viewport_rows: usize) -> u16 {
        self.caret_row()
            .saturating_sub(viewport_rows.saturating_sub(1)) as u16
    }

    /// Keep `top` as the first visible row, moving it the minimum needed to
    /// reveal the caret, so the view only scrolls once the caret leaves it.
    pub fn viewport_top(&self, top: usize, viewport_rows: usize) -> usize {
        let caret = self.caret_row();
        let last_top = self.visual_rows.len().saturating_sub(viewport_rows.max(1));
        top.min(caret)
            .max(caret.saturating_sub(viewport_rows.saturating_sub(1)))
            .min(last_top)
    }

    pub fn caret_row(&self) -> usize {
        self.position().0
    }

    pub fn page_cursor(&self, viewport_rows: usize, down: bool) -> usize {
        let (current_row, column) = self.position();
        let target_row = if down {
            current_row
                .saturating_add(viewport_rows)
                .min(self.visual_rows.len().saturating_sub(1))
        } else {
            current_row.saturating_sub(viewport_rows)
        };
        self.offset_at(target_row, column)
    }

    pub fn offset_at(&self, visual_row: usize, column: usize) -> usize {
        self.row_at(visual_row)
            .or_else(|| self.row_at(self.visual_rows.len().saturating_sub(1)))
            .map_or(0, |row| offset_in_row(row, column))
    }
}

fn offset_in_row(row: Row<'_>, column: usize) -> usize {
    let mut offset = row.text.len();
    let mut used = 0;
    for cell in cells(row.text, row.column) {
        if column < used + cell.width {
            offset = cell.byte;
            break;
        }
        used += cell.width;
    }
    if offset == row.text.len() && !row.final_in_line {
        offset = cells(row.text, row.column)
            .last()
            .map_or(0, |cell| cell.byte);
    }
    row.start + offset
}
