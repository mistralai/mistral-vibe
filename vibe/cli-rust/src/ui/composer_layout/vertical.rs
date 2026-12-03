//! Up/Down moves through the composer's visual rows.

use super::{offset_in_row, wrap, ComposerLayout};

impl ComposerLayout<'_> {
    /// Up/Down target as `(offset, moved)` at the caret's column.
    pub fn vertical_offset(&self, down: bool) -> (usize, bool) {
        self.vertical_move(down, None, false)
    }

    /// Up/Down target as `(offset, moved)`, aiming at `column` or else the caret's.
    /// With `skip_caret_rows` (vim Normal mode), a move passes over the empty row after a full line.
    pub fn vertical_move(
        &self,
        down: bool,
        column: Option<usize>,
        skip_caret_rows: bool,
    ) -> (usize, bool) {
        let (current, caret_column) = self.position();
        let column = column.unwrap_or(caret_column);
        let step = |row: usize| match down {
            true => (row + 1 < self.visual_rows.len()).then_some(row + 1),
            false => row.checked_sub(1),
        };
        let target = step(current).and_then(|row| {
            match skip_caret_rows && wrap::caret_only(&self.visual_rows, row) {
                true => step(row),
                false => Some(row),
            }
        });
        let Some(target) = target else {
            return (if down { self.body.len() } else { 0 }, false);
        };
        let row = self.row_at(target);
        (
            row.map_or(self.cursor, |row| offset_in_row(row, column)),
            true,
        )
    }

    /// The caret's column in its visual row.
    pub fn column(&self) -> usize {
        self.position().1
    }
}
