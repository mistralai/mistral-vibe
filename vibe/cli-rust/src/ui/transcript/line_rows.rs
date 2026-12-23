//! The document rows a triple click through a transcript row takes: its logical line, or its whole code block.

use super::document::{push_rows, Painted};
use super::viewport::measure;
use super::{entry, placement};
use crate::app::App;
use crate::selection::{line_through, Folds};

/// The document rows `(top, bottom)` of the logical line, or code block, through document row `row`.
pub(crate) fn line_rows(app: &App, row: u16) -> Option<(u16, u16)> {
    let (transcript, cache) = crate::subagents::active_transcript(app);
    let width = cache.width();
    if width == 0 {
        return None;
    }
    let banner = super::banner(app, width, transcript.is_empty());
    let layout = cache.layout(transcript.revision())?;
    let banner_height = measure(banner.lines(), width);
    if row < banner_height {
        let painted = Painted {
            lines: banner.lines(),
            folds: banner.folds(),
            gaps: banner.gaps(),
        };
        return Some(through(row, 0, painted, width, false));
    }
    let (top, positioned) = placement::placed(layout, banner_height, app.view.queue_spacer)
        .find(|(top, positioned)| (*top..top.saturating_add(positioned.height)).contains(&row))?;
    let value = transcript.entry(positioned.index)?;
    let details = layout.details_of(positioned.index);
    let expansion = entry::ExpansionView::of(&app.view.expanded, &value, details, app.view.raw);
    let rendered = placement::render(app, &value, width, expansion);
    let painted = Painted {
        lines: rendered.lines(),
        folds: rendered.folds(),
        gaps: rendered.gaps(),
    };
    Some(through(row, top, painted, width, positioned.prewrapped))
}

/// The line through `row` among the rows `painted` lays out from row `top`.
fn through(row: u16, top: u16, painted: Painted<'_>, width: u16, prewrapped: bool) -> (u16, u16) {
    let mut rows = Vec::new();
    push_rows(
        &mut rows,
        &mut Vec::new(),
        top,
        painted,
        width,
        prewrapped,
        top..u16::MAX,
    );
    let folds = Folds { x: 0, rows };
    let (top, bottom) = line_through(row.into(), |y| {
        u16::try_from(y).is_ok_and(|y| folds.joins(y))
    });
    (top.max(0) as u16, bottom.max(0) as u16)
}
