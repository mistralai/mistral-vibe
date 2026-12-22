//! Table assembly from the pulldown-cmark event stream.

use pulldown_cmark::Alignment;

use super::{Block, Sc};

/// A table being assembled from its column alignments and cells.
#[derive(Default)]
pub(super) struct TableB {
    alignments: Vec<Alignment>,
    headers: Vec<Vec<Sc>>,
    rows: Vec<Vec<Vec<Sc>>>,
    row: Vec<Vec<Sc>>,
    in_head: bool,
}

impl TableB {
    pub fn new(alignments: Vec<Alignment>) -> Self {
        Self {
            alignments,
            ..Self::default()
        }
    }

    pub fn start_head(&mut self) {
        self.in_head = true;
    }

    pub fn end_head(&mut self) {
        self.in_head = false;
    }

    pub fn end_cell(&mut self, cell: Vec<Sc>) {
        if self.in_head {
            self.headers.push(cell);
        } else {
            self.row.push(cell);
        }
    }

    pub fn end_row(&mut self) {
        self.rows.push(std::mem::take(&mut self.row));
    }

    pub fn finish(self) -> Block {
        Block::Table {
            alignments: self.alignments,
            headers: self.headers,
            rows: self.rows,
        }
    }
}
