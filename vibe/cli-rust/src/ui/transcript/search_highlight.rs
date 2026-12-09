//! Highlight active transcript-search matches on visible rows and scroll to the selected hit.

mod rows;

use std::collections::HashSet;

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::Line;

use self::rows::find_rendered_matches;
use super::{entry, sticky};
use crate::app::App;
use crate::selection::Fold;
use crate::transcript::{Transcript, TranscriptEntry, TurnDetails};
use crate::transcript_search::index::ready_needle;
use crate::transcript_search::ScrollRequest;
use crate::ui::markdown::MarkdownCache;
use crate::ui::theme;
use crate::utils::transcript_cache::TranscriptLayout;

/// Active search state read before borrowing `app.view` during transcript rendering.
pub(super) struct SearchHighlight {
    pub normalized_query: String,
    pub current_entry_id: Option<String>,
    pub current_occurrence: usize,
}

impl SearchHighlight {
    pub(super) fn of(app: &App) -> Option<Self> {
        let query = crate::transcript_search::active_query(app)?;
        let normalized_query = ready_needle(query)?;
        let current = crate::transcript_search::current_hit(app);
        Some(Self {
            normalized_query,
            current_entry_id: current.map(|hit| hit.entry_id.to_string()),
            current_occurrence: current.map_or(0, |hit| hit.occurrence),
        })
    }
}

/// Number of prepended `Worked for` / tool-group header rows (each preceded by a gap row) above an entry's own content.
pub(super) fn header_rows(
    entry: &TranscriptEntry<'_>,
    details: Option<&TurnDetails>,
    details_view: Option<entry::DetailsView<'_>>,
) -> usize {
    let details_header = usize::from(details.is_some_and(|group| group.first == entry.index)) * 2;
    let shown = details_view.is_none_or(|step| step.expanded);
    let group_header =
        usize::from(shown && entry.group.as_ref().is_some_and(|group| group.first)) * 2;
    details_header + group_header
}

/// Resolve a pending search jump to a transcript scroll offset (rows from bottom).
pub(super) fn resolve_scroll(
    request: &ScrollRequest,
    layout: &TranscriptLayout,
    transcript: &Transcript,
    expanded: &HashSet<String>,
    markdown_cache: &mut MarkdownCache,
    pin: &sticky::Geometry<'_>,
    (total, viewport, width, raw, pulse_frame): (u16, u16, u16, bool, usize),
) -> Option<u16> {
    let positioned = layout
        .entries
        .iter()
        .find(|entry| entry.index == request.entry_index)?;
    let entry_top = pin.top.saturating_add(positioned.top);
    let row_in_entry = match_row_in_entry(
        transcript,
        layout,
        expanded,
        markdown_cache,
        positioned.index,
        (width, positioned.prewrapped, raw, pulse_frame),
        &request.query,
        request.occurrence,
    )
    .unwrap_or(0);
    let match_row = entry_top.saturating_add(row_in_entry);
    let max_scroll = total.saturating_sub(viewport);
    if max_scroll == 0 {
        return Some(0);
    }
    let context = (viewport / 3).max(2);
    let desired_top = match_row.saturating_sub(context);
    let inset = sticky::inset(pin, desired_top);
    let landing = if match_row < desired_top.saturating_add(inset) {
        match_row.saturating_sub(inset)
    } else {
        desired_top
    };
    Some(max_scroll.saturating_sub(landing.min(max_scroll)))
}

/// Locate the rendered visual row offset of `occurrence` inside `entry_index`.
#[allow(clippy::too_many_arguments)]
fn match_row_in_entry(
    transcript: &Transcript,
    layout: &TranscriptLayout,
    expanded: &HashSet<String>,
    markdown_cache: &mut MarkdownCache,
    entry_index: usize,
    (width, prewrapped, raw, pulse_frame): (u16, bool, bool, usize),
    query: &str,
    occurrence: usize,
) -> Option<u16> {
    let needle = ready_needle(query)?;
    let value = transcript.entry(entry_index)?;
    let details = layout.details_of(entry_index);
    let expansion = entry::ExpansionView::of(expanded, &value, details, raw);
    let skip = header_rows(&value, details, expansion.details);
    let rendered = entry::render(
        &value,
        width,
        expansion,
        pulse_frame,
        entry::QueueView::default(),
        false,
        Some(markdown_cache),
    );
    let matches = find_rendered_matches(
        rendered.lines(),
        rendered.folds(),
        skip,
        prewrapped,
        width,
        &needle,
    );
    matches
        .get(occurrence)
        .and_then(|spans| spans.first())
        .map(|&(row, _, _)| u16::try_from(row).unwrap_or(u16::MAX))
}

/// Highlight all occurrences of `highlight.normalized_query` in `rect`, marking the active hit reversed.
pub(super) fn paint_entry(
    buffer: &mut Buffer,
    rect: Rect,
    (offset, skip, prewrapped): (u16, usize, bool),
    (lines, folds): (&[Line<'static>], &[Option<Fold>]),
    entry_id: &str,
    highlight: &SearchHighlight,
) {
    if rect.is_empty() || highlight.normalized_query.is_empty() {
        return;
    }
    let is_current_entry = highlight.current_entry_id.as_deref() == Some(entry_id);
    let matches = find_rendered_matches(
        lines,
        folds,
        skip,
        prewrapped,
        rect.width,
        &highlight.normalized_query,
    );
    let hit_style = theme::text(theme::text_accent()).add_modifier(Modifier::BOLD);
    let current_style = hit_style.add_modifier(Modifier::REVERSED);
    let visible_start = usize::from(offset);
    let visible_end = visible_start + usize::from(rect.height);
    for (occ, spans) in matches.into_iter().enumerate() {
        let style = match is_current_entry && occ == highlight.current_occurrence {
            true => current_style,
            false => hit_style,
        };
        for (row, col, col_width) in spans {
            if row < visible_start || row >= visible_end {
                continue;
            }
            paint_cells(
                buffer,
                rect,
                (row - visible_start) as u16,
                col,
                col_width,
                style,
            );
        }
    }
}

fn paint_cells(buffer: &mut Buffer, rect: Rect, dy: u16, col: u16, width: u16, style: Style) {
    let y = rect.y.saturating_add(dy);
    for dx in 0..width {
        let x = rect.x.saturating_add(col).saturating_add(dx);
        if x < rect.right() {
            if let Some(cell) = buffer.cell_mut((x, y)) {
                cell.set_style(style);
            }
        }
    }
}
