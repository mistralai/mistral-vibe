//! Whole-cell rectangles of one markdown table: the cell nearest the pointer, the painted rows and the TSV copy.

use super::region::RowSpan;
use super::table::{TableCellHit, TableCellKey};

/// Rows from `at` to `[start, end)`, zero inside it.
fn distance(at: u16, start: u16, end: u16) -> u16 {
    start.saturating_sub(at) + at.saturating_sub(end.saturating_sub(1).max(start))
}

/// The cell of `anchor`'s table nearest `at` by row and by column; a tie, on a border, takes the one nearer the anchor.
pub(super) fn nearest<'a>(
    hitmap: &'a [TableCellHit],
    anchor: &TableCellKey,
    at: (u16, u16),
) -> Option<&'a TableCellHit> {
    let table = || hitmap.iter().filter(|cell| cell.key.same_table(anchor));
    let row = table()
        .min_by_key(|cell| {
            let area = cell.area;
            (
                distance(at.1, area.y, area.bottom()),
                cell.key.row.abs_diff(anchor.row),
            )
        })?
        .key
        .row;
    let column = table()
        .min_by_key(|cell| {
            let area = cell.area;
            (
                distance(at.0, area.x, area.right()),
                cell.key.column.abs_diff(anchor.column),
            )
        })?
        .key
        .column;
    table().find(|cell| cell.key.row == row && cell.key.column == column)
}

/// The cells of `anchor`'s table between it and `corner` (`(row, column)`), in row-major order.
fn cells<'a>(
    hitmap: &'a [TableCellHit],
    anchor: &'a TableCellKey,
    (row, column): (usize, usize),
) -> impl Iterator<Item = &'a TableCellHit> {
    let rows = anchor.row.min(row)..=anchor.row.max(row);
    let columns = anchor.column.min(column)..=anchor.column.max(column);
    hitmap.iter().filter(move |cell| {
        cell.key.same_table(anchor)
            && rows.contains(&cell.key.row)
            && columns.contains(&cell.key.column)
    })
}

/// Document rows painted for the rectangle: each cell's text rows, or one column at an empty cell's left padding.
pub(super) fn spans(
    hitmap: &[TableCellHit],
    anchor: &TableCellKey,
    corner: (usize, usize),
) -> Vec<RowSpan> {
    cells(hitmap, anchor, corner)
        .flat_map(|cell| {
            if cell.spans.is_empty() {
                let area = cell.area;
                let x = area.x.saturating_add(1).min(area.right().saturating_sub(1));
                return vec![(area.y, x, x)];
            }
            cell.spans
                .iter()
                .map(|span| (span.y, span.x0, span.x1))
                .collect()
        })
        .collect()
}

/// The rectangle as TSV, one line per row; a field starting with `"` is quoted for spreadsheets.
pub(super) fn tsv(
    hitmap: &[TableCellHit],
    anchor: &TableCellKey,
    corner: (usize, usize),
) -> String {
    let mut out = String::new();
    let mut row = None;
    for cell in cells(hitmap, anchor, corner) {
        if let Some(previous) = row {
            out.push(if previous == cell.key.row { '\t' } else { '\n' });
        }
        row = Some(cell.key.row);
        let field: String = cell
            .text
            .chars()
            .map(|c| match c {
                '\t' | '\n' | '\r' => ' ',
                c => c,
            })
            .collect();
        match field.starts_with('"') {
            true => out.push_str(&format!("\"{}\"", field.replace('"', "\"\""))),
            false => out.push_str(&field),
        }
    }
    out
}
