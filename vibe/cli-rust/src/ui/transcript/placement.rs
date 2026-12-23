//! Where a copy lays out each transcript entry in the document, and how it renders one.

use super::entry;
use crate::app::App;
use crate::transcript::TranscriptEntry;
use crate::utils::transcript_cache::{LayoutEntry, QueueSpacer, TranscriptLayout};

/// The document row the first entry starts on: one gap row below the banner's `banner_height` rows.
pub(super) fn entries_top(layout: &TranscriptLayout, banner_height: u16) -> u16 {
    banner_height.saturating_add(u16::from(!layout.entries.is_empty()))
}

/// Each entry that paints rows, with the document row it starts on.
pub(super) fn placed(
    layout: &TranscriptLayout,
    banner_height: u16,
    spacer: QueueSpacer,
) -> impl Iterator<Item = (u16, &LayoutEntry)> {
    let top = entries_top(layout, banner_height);
    layout
        .entries
        .iter()
        .filter(|positioned| positioned.height > 0)
        .map(move |positioned| {
            (
                top.saturating_add(spacer.offset(positioned.top)),
                positioned,
            )
        })
}

/// Render `value` the way a copy reads it, off the markdown cache.
pub(super) fn render(
    app: &App,
    value: &TranscriptEntry<'_>,
    width: u16,
    expansion: entry::ExpansionView,
) -> entry::RenderedEntry {
    let queue = entry::QueueView {
        selected: app.queue.selected.as_deref() == Some(value.id),
        paused: app.queue.header_shortcuts(),
        // The header's keys are chrome: a copy across it takes only its label.
        hints: &[],
        note: None,
    };
    entry::render(
        value,
        width,
        expansion,
        app.view.pulse_frame,
        queue,
        app.rewind.entry_id.as_deref() == Some(value.id),
        None,
    )
}
