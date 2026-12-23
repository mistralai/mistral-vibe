//! Paragraph granularity: a triple click selects whole logical lines, their soft-wrapped rows included, or whole code blocks.

use crate::app::{App, Selection};
use crate::selection::{region, Granularity, RegionId, ScrollTarget};

/// The point rows `(top, bottom)` of the logical lines under a paragraph gesture's anchor and head.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Lines {
    pub anchor: (i32, i32),
    pub head: (i32, i32),
}

impl Lines {
    /// Follow rows above that went away, as the selection's points do; rows above the document go negative.
    pub fn shift(&mut self, rows: i32) {
        for line in [&mut self.anchor, &mut self.head] {
            *line = (line.0 + rows, line.1 + rows);
        }
    }
}

/// The rows `(top, bottom)` of the line through `row`, given which rows go on with the row above.
pub fn line_through(row: i32, continues: impl Fn(i32) -> bool) -> (i32, i32) {
    let (mut top, mut bottom) = (row, row);
    while continues(top) {
        top -= 1;
    }
    while continues(bottom + 1) {
        bottom += 1;
    }
    (top, bottom)
}

/// Widen a paragraph gesture to the lines under its anchor and head; other gestures keep their own rows.
pub(super) fn update(app: &mut App) {
    let paragraph = app.selection.granularity == Granularity::Paragraph;
    let Some(selection) = app.selection.region.as_ref() else {
        return;
    };
    let lines = (paragraph && selection.table_cell.is_none()).then(|| {
        let line = |row: i32| extent(app, selection, row);
        let holds = |(top, bottom): (i32, i32), row: i32| (top..=bottom).contains(&row);
        let anchor = selection
            .lines
            .map_or_else(|| line(selection.anchor.1), |l| l.anchor);
        let head = match selection.lines {
            Some(lines) if holds(lines.head, selection.head.1) => lines.head,
            _ if holds(anchor, selection.head.1) => anchor,
            _ => line(selection.head.1),
        };
        Lines { anchor, head }
    });
    if let Some(selection) = app.selection.region.as_mut() {
        selection.lines = lines;
    }
}

/// The point rows of the logical line through point row `row` of `selection`'s surface.
fn extent(app: &App, selection: &Selection, row: i32) -> (i32, i32) {
    let trust = || crate::ui::trust_folders_selection::line_rows(app, row);
    let rows = match selection.scroll_target {
        ScrollTarget::Trust => trust(),
        // A trust dialog that fits, and a scrolling one's footer, still lay out the trust details.
        ScrollTarget::None if selection.owner == RegionId::Main && app.trust.details.is_some() => {
            trust()
        }
        ScrollTarget::Transcript => transcript(app, row),
        ScrollTarget::Output => output(app, row),
        ScrollTarget::None => Some(frame(app, selection.owner, row)),
    };
    rows.unwrap_or((row, row))
}

/// A transcript row's line, from the folds of the entry painting it.
fn transcript(app: &App, row: i32) -> Option<(i32, i32)> {
    let (top, bottom) = crate::ui::transcript::line_rows(app, u16::try_from(row).ok()?)?;
    Some((top.into(), bottom.into()))
}

/// A task output row's line: the rows its wrap cut from one output line.
fn output(app: &App, row: i32) -> Option<(i32, i32)> {
    let rows = app.tasks_panel.shown()?.output.rows();
    let line = |row: i32| Some(rows.get(usize::try_from(row).ok()?)?.line);
    line(row)?;
    Some(line_through(row, |row| {
        line(row).is_some_and(|line_index| line(row - 1) == Some(line_index))
    }))
}

/// A painted row's line, from the folds its surface published for the frame.
fn frame(app: &App, owner: RegionId, row: i32) -> (i32, i32) {
    let folds = region::folds(app, owner);
    let origin = region::get(app, owner).origin(ScrollTarget::None);
    line_through(row, |row| {
        u16::try_from(row + origin).is_ok_and(|y| folds.joins(y))
    })
}
