//! Delimiters stretched to the height of a multi-row layout.

use super::{display_width, Layout, MAX_COLUMNS};

impl Layout {
    pub(super) fn fenced(self, left: &str, right: &str) -> Option<Self> {
        if self.rows.len() == 1 {
            return Some(Self::text(format!("{left}{}{right}", self.rows[0])));
        }
        let width = self.width();
        if width + 2 > MAX_COLUMNS {
            return None;
        }
        let (last, baseline) = (self.rows.len().checked_sub(1)?, self.baseline);
        let rows = self
            .rows
            .into_iter()
            .enumerate()
            .map(|(index, row)| {
                let padding = " ".repeat(width - display_width(&row));
                let left = piece(left, index, last, baseline);
                format!(
                    "{left}{row}{padding}{}",
                    piece(right, index, last, baseline)
                )
            })
            .collect();
        Some(Self { rows, baseline })
    }
}

fn piece(delimiter: &str, index: usize, last: usize, baseline: usize) -> &str {
    let (top, middle, bottom) = match delimiter {
        "(" => ("⎛", "⎜", "⎝"),
        ")" => ("⎞", "⎟", "⎠"),
        "[" => ("⎡", "⎢", "⎣"),
        "]" => ("⎤", "⎥", "⎦"),
        "⌈" => ("⎡", "⎢", "⎢"),
        "⌉" => ("⎤", "⎥", "⎥"),
        "⌊" => ("⎢", "⎢", "⎣"),
        "⌋" => ("⎥", "⎥", "⎦"),
        "{" => ("⎧", if index == baseline { "⎨" } else { "⎪" }, "⎩"),
        "}" => ("⎫", if index == baseline { "⎬" } else { "⎪" }, "⎭"),
        "|" => ("│", "│", "│"),
        "‖" | "" => (delimiter, delimiter, delimiter),
        // Angle brackets have no extension pieces: draw them once, on the baseline.
        _ if index == baseline => return delimiter,
        _ => return " ",
    };
    match index {
        0 => top,
        _ if index == last => bottom,
        _ => middle,
    }
}
