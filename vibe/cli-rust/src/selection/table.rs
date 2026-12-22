//! Logical markdown table-cell selection independent of painted borders.

use std::ops::Range;
use std::sync::Arc;

use ratatui::layout::Rect;

use super::region::RowSpan;
use super::{table_grid, Granularity};
use crate::app::App;
use crate::utils::graphemes::{char_slice, column_at_offset, glyphs, offset_at_column, Glyph};

/// The `vibe.user_copied_text` source of a copied cell rectangle.
pub const TABLE_CELLS_COPY_SOURCE: &str = "table_cells";

#[derive(Clone, PartialEq, Eq)]
pub struct TableCellKey {
    pub entry_id: String,
    pub table: usize,
    pub row: usize,
    pub column: usize,
}

impl TableCellKey {
    /// Whether `other` is a cell of the same table of the same entry.
    pub fn same_table(&self, other: &Self) -> bool {
        self.entry_id == other.entry_id && self.table == other.table
    }
}

#[derive(Clone)]
pub struct TableCellSpan {
    pub y: u16,
    pub x0: u16,
    pub x1: u16,
    pub text_start: usize,
    pub text_end: usize,
}

#[derive(Clone)]
pub struct TableCellSelection {
    pub key: TableCellKey,
    text: Arc<str>,
    anchor: usize,
    head: usize,
    /// `(row, column)` of the head cell once the pointer left the anchor's.
    corner: Option<(usize, usize)>,
}

pub struct TableCellHit {
    pub key: TableCellKey,
    pub area: Rect,
    pub spans: Vec<TableCellSpan>,
    pub text: Arc<str>,
}

pub(super) fn selection_at(app: &App, at: (u16, u16)) -> Option<TableCellSelection> {
    let point = document_point(app, at)?;
    app.view
        .table_hitmap
        .iter()
        .find(|cell| cell.contains(point))
        .and_then(|cell| cell.selection_at(point))
}

pub(super) fn drag(app: &mut App, at: (u16, u16)) -> Option<i32> {
    let point = document_point(app, at)?;
    drag_to_document_point(app, point)
}

pub(super) fn follow_scroll(app: &mut App) {
    let Some((x, y)) = app
        .selection
        .region
        .as_ref()
        .map(|selection| selection.head)
    else {
        return;
    };
    let Ok(y) = u16::try_from(y) else {
        return;
    };
    drag_to_document_point(app, (x, y));
}

pub(super) fn head_screen_row(app: &App) -> Option<i32> {
    let selection = app.selection.region.as_ref()?;
    let pointer_y = u16::try_from(selection.head.1.max(0)).unwrap_or(u16::MAX);
    selection
        .table_cell
        .as_ref()?
        .head_row(&app.view.table_hitmap, pointer_y)
        .map(|row| i32::from(row) + app.view.selection_region.top)
}

fn drag_to_document_point(app: &mut App, point: (u16, u16)) -> Option<i32> {
    let selected = app
        .selection
        .region
        .as_mut()
        .and_then(|selection| selection.table_cell.as_mut())?;
    let cell = table_grid::nearest(&app.view.table_hitmap, &selected.key, point)?;
    selected.drag_to(cell, point);
    selected
        .head_row(&app.view.table_hitmap, point.1)
        .map(|row| i32::from(row) + app.view.selection_region.top)
}

pub(super) fn screen_spans(app: &App, selected: &TableCellSelection, chat: Rect) -> Vec<RowSpan> {
    let hitmap = &app.view.table_hitmap;
    let spans = match selected.corner {
        Some(corner) => table_grid::spans(hitmap, &selected.key, corner),
        None => hitmap
            .iter()
            .find(|cell| cell.key == selected.key)
            .map(|cell| selected.spans(cell, app.selection.granularity))
            .unwrap_or_default(),
    };
    spans
        .into_iter()
        .filter_map(|(document_y, x0, x1)| {
            let y = i32::from(document_y) + app.view.selection_region.top;
            (y >= i32::from(chat.y) && y < i32::from(chat.bottom())).then_some((
                y as u16,
                x0.max(chat.x),
                x1.min(chat.right().saturating_sub(1)),
            ))
        })
        .filter(|(_, x0, x1)| x0 <= x1)
        .collect()
}

fn document_point(app: &App, at: (u16, u16)) -> Option<(u16, u16)> {
    let y = i32::from(at.1) - app.view.selection_region.top;
    Some((at.0, u16::try_from(y).ok()?))
}

impl TableCellHit {
    pub(super) fn contains(&self, at: (u16, u16)) -> bool {
        at.0 >= self.area.x
            && at.0 < self.area.right()
            && at.1 >= self.area.y
            && at.1 < self.area.bottom()
    }

    pub(super) fn selection_at(&self, at: (u16, u16)) -> Option<TableCellSelection> {
        let offset = self.offset_at(at)?;
        Some(TableCellSelection {
            key: self.key.clone(),
            text: self.text.clone(),
            anchor: offset,
            head: offset,
            corner: None,
        })
    }

    fn offset_at(&self, at: (u16, u16)) -> Option<usize> {
        let (Some(first), Some(last)) = (self.spans.first(), self.spans.last()) else {
            return Some(0);
        };
        if at.1 < first.y {
            return Some(first.text_start);
        }
        if at.1 > last.y {
            return Some(last.text_end.saturating_sub(1));
        }
        let line = self.spans.iter().find(|span| span.y == at.1);
        let Some(line) = line else {
            return self
                .spans
                .iter()
                .rev()
                .find(|span| span.y < at.1)
                .map(|span| span.text_end.saturating_sub(1));
        };
        let text = char_slice(&self.text, line.text_start..line.text_end);
        Some(line.text_start + offset_at_column(text, at.0.saturating_sub(line.x0)))
    }
}

impl TableCellSelection {
    pub(crate) fn head_offset(&self) -> usize {
        self.head
    }

    /// Whether the selection spans whole cells rather than text in one cell.
    pub(crate) fn is_rectangle(&self) -> bool {
        self.corner.is_some()
    }

    pub(super) fn drag_to(&mut self, cell: &TableCellHit, at: (u16, u16)) {
        if cell.key != self.key {
            self.corner = Some((cell.key.row, cell.key.column));
            return;
        }
        self.corner = None;
        if let Some(offset) = cell.offset_at(at) {
            self.head = offset;
        }
    }

    pub(super) fn spans(&self, cell: &TableCellHit, granularity: Granularity) -> Vec<RowSpan> {
        let range = self.range(granularity);
        cell.spans
            .iter()
            .filter_map(|span| {
                let start = range.start.max(span.text_start);
                let end = range.end.min(span.text_end);
                if start >= end {
                    return None;
                }
                let text = char_slice(&self.text, span.text_start..span.text_end);
                let x0 = span
                    .x0
                    .checked_add(column_at_offset(text, start - span.text_start))?;
                let x1 = span
                    .x0
                    .checked_add(column_at_offset(text, end - span.text_start))?
                    .checked_sub(1)?;
                (x0 <= x1 && x1 <= span.x1).then_some((span.y, x0, x1))
            })
            .collect()
    }

    pub(super) fn selected_text(
        &self,
        hitmap: &[TableCellHit],
        granularity: Granularity,
    ) -> String {
        match self.corner {
            Some(corner) => table_grid::tsv(hitmap, &self.key, corner),
            None => char_slice(&self.text, self.range(granularity)).to_owned(),
        }
    }

    /// The document row of the head: the in-cell head's row, else the pointer's row clamped to the head cell.
    fn head_row(&self, hitmap: &[TableCellHit], pointer_y: u16) -> Option<u16> {
        let (row, column) = self.corner.unwrap_or((self.key.row, self.key.column));
        let cell = hitmap.iter().find(|cell| {
            cell.key.same_table(&self.key) && cell.key.row == row && cell.key.column == column
        })?;
        let in_cell = self
            .corner
            .is_none()
            .then(|| {
                cell.spans
                    .iter()
                    .find(|span| self.head >= span.text_start && self.head < span.text_end)
            })
            .flatten();
        let area = cell.area;
        let clamped = pointer_y.min(area.bottom().saturating_sub(1)).max(area.y);
        Some(in_cell.map_or(clamped, |span| span.y))
    }

    fn range(&self, granularity: Granularity) -> Range<usize> {
        let glyphs: Vec<Glyph> = glyphs(&self.text).collect();
        let Some(last) = glyphs.last() else {
            return 0..0;
        };
        if granularity == Granularity::Paragraph {
            return 0..last.chars.end;
        }
        let at = |offset: usize| {
            glyphs
                .iter()
                .rposition(|glyph| glyph.chars.start <= offset)
                .unwrap_or(0)
        };
        let mut start = at(self.anchor.min(self.head));
        let mut end = at(self.anchor.max(self.head));
        if granularity == Granularity::Word {
            if glyphs[start].word {
                while start > 0 && glyphs[start - 1].word {
                    start -= 1;
                }
            }
            if glyphs[end].word {
                while end + 1 < glyphs.len() && glyphs[end + 1].word {
                    end += 1;
                }
            }
        }
        glyphs[start].chars.start..glyphs[end].chars.end
    }
}
