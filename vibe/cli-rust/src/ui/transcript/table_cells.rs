//! Translate entry-local markdown table cells into transcript document coordinates.

use std::collections::HashSet;

use ratatui::layout::Rect;

use super::entry::{ExpansionView, RenderedEntry};
use crate::app::App;
use crate::selection::{TableCellHit, TableCellKey, TableCellSpan};
use crate::transcript::{Transcript, TranscriptEntry};
use crate::ui::markdown;
use crate::utils::transcript_cache::TranscriptLayout;

/// The table cell selection a frame collects cells for.
pub(crate) struct SelectedCell {
    pub key: TableCellKey,
    /// The in-cell head offset.
    pub head: usize,
    /// Collect the table's whole grid, rows off screen included: a drag or its pending copy reads them.
    pub whole_grid: bool,
}

impl SelectedCell {
    pub(super) fn of(app: &App) -> Option<Self> {
        let selection = app.selection.region.as_ref()?;
        let cell = selection.table_cell.as_ref()?;
        Some(Self {
            key: cell.key.clone(),
            head: cell.head_offset(),
            whole_grid: app.selection.drag.is_some() || selection.pending_copy,
        })
    }
}

/// Where an entry's table cells land: the document column, the visible document rows and the selection.
#[derive(Clone, Copy)]
pub(super) struct Placement<'a> {
    pub x: u16,
    pub visible: (u16, u16),
    pub selected: Option<&'a SelectedCell>,
}

/// The transcript state that finds and expands an entry the viewport walk skipped.
pub(super) struct Entries<'a> {
    pub transcript: &'a Transcript,
    pub layout: &'a TranscriptLayout,
    pub expanded: &'a HashSet<String>,
    pub raw: bool,
}

impl<'a> Placement<'a> {
    /// Cells at column `x`, visible between `screen` rows of a document whose row zero is on screen row `origin`.
    pub(super) fn new(
        x: u16,
        origin: i32,
        screen: [i32; 2],
        selected: Option<&'a SelectedCell>,
    ) -> Self {
        let [top, bottom] = screen.map(|y| u16::try_from((y - origin).max(0)).unwrap_or(u16::MAX));
        Self {
            x,
            visible: (top, bottom),
            selected,
        }
    }
}

/// Add the selected table's whole grid when the viewport walk skipped its entry, rendered by `render` from its cached markdown.
pub(super) fn collect_unwalked<'a>(
    tables: &mut Vec<TableCellHit>,
    at: Placement<'_>,
    entries: Entries<'a>,
    document_y: impl FnOnce(u16) -> i32,
    render: impl FnOnce(&TranscriptEntry<'a>, ExpansionView<'a>) -> RenderedEntry,
) {
    let Some(selected) = at.selected.filter(|selected| selected.whole_grid) else {
        return;
    };
    if tables.iter().any(|cell| cell.key.same_table(&selected.key)) {
        return;
    }
    let Entries {
        transcript,
        layout,
        expanded,
        raw,
    } = entries;
    let Some(entry) = transcript.entry_by_id(&selected.key.entry_id) else {
        return;
    };
    let Some(row) = layout.entries.iter().find(|row| row.index == entry.index) else {
        return;
    };
    let expansion = ExpansionView::of(expanded, &entry, layout.details_of(entry.index), raw);
    if !expansion.content_visible(&entry) {
        return;
    }
    let Ok(document_y) = u16::try_from(document_y(row.top)) else {
        return;
    };
    let rendered = render(&entry, expansion);
    tables.extend(collect(&entry, rendered.table_cells(), document_y, at));
}

pub(super) fn collect(
    entry: &TranscriptEntry<'_>,
    cells: &[markdown::TableCell],
    document_y: u16,
    at: Placement<'_>,
) -> Vec<TableCellHit> {
    let Placement {
        x: document_x,
        visible: (visible_top, visible_bottom),
        selected,
    } = at;
    cells
        .iter()
        .filter_map(|cell| {
            let area = Rect {
                x: cell.area.x.saturating_add(document_x),
                y: cell.area.y.saturating_add(document_y),
                ..cell.area
            };
            let visible = area.y < visible_bottom && area.bottom() > visible_top;
            let selected_table = selected.filter(|selected| {
                selected.key.entry_id == entry.id && selected.key.table == cell.table
            });
            let selected_head = selected_table.and_then(|selected| {
                let key = &selected.key;
                (key.row == cell.row && key.column == cell.column).then_some(selected.head)
            });
            // A drag's cell rectangle spans the selected table's whole grid, rows scrolled away included.
            let whole_grid = selected_table.is_some_and(|selected| selected.whole_grid);
            if !visible && !whole_grid && selected_head.is_none() {
                return None;
            }
            Some(TableCellHit {
                key: TableCellKey {
                    entry_id: entry.id.to_owned(),
                    table: cell.table,
                    row: cell.row,
                    column: cell.column,
                },
                area,
                spans: visible_spans(
                    &cell.spans,
                    document_y,
                    document_x,
                    visible_top,
                    visible_bottom,
                    selected_head,
                ),
                text: cell.text.clone(),
            })
        })
        .collect()
}

fn visible_spans(
    spans: &[markdown::TableCellSpan],
    document_y: u16,
    document_x: u16,
    visible_top: u16,
    visible_bottom: u16,
    selected_head: Option<usize>,
) -> Vec<TableCellSpan> {
    let before = spans
        .iter()
        .rposition(|span| span.y.saturating_add(document_y) < visible_top);
    let after = spans
        .iter()
        .position(|span| span.y.saturating_add(document_y) >= visible_bottom);
    spans
        .iter()
        .enumerate()
        .filter_map(|(index, span)| {
            let y = span.y.saturating_add(document_y);
            let visible = y >= visible_top && y < visible_bottom;
            let owns_head =
                selected_head.is_some_and(|head| head >= span.text_start && head < span.text_end);
            (visible || owns_head || before == Some(index) || after == Some(index)).then_some(
                TableCellSpan {
                    y,
                    x0: span.x0.saturating_add(document_x),
                    x1: span.x1.saturating_add(document_x),
                    text_start: span.text_start,
                    text_end: span.text_end,
                },
            )
        })
        .collect()
}
