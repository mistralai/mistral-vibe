//! Aligned equations, matrices and cases, bounded in rows and columns.

use super::{display_width, Layout, MathMode, MathParser, SequenceEnd, MAX_COLUMNS, MAX_ROWS};

#[derive(Clone, Copy, PartialEq)]
enum Align {
    /// `aligned`: right-aligned left sides, left-aligned right sides.
    Pairs,
    Center,
    Left,
}

impl MathParser<'_> {
    pub(super) fn grid(&mut self) -> Option<Layout> {
        if self.mode == MathMode::Inline {
            return None;
        }
        let (name, remaining) = self
            .remaining
            .trim_start()
            .strip_prefix('{')?
            .split_once('}')?;
        let (fence, align) = match name {
            "aligned" | "align" | "align*" | "split" | "gathered" | "gather" | "gather*"
            | "equation" | "equation*" => (None, Align::Pairs),
            "matrix" | "smallmatrix" | "array" => (Some(("", "")), Align::Center),
            "pmatrix" => (Some(("(", ")")), Align::Center),
            "bmatrix" => (Some(("[", "]")), Align::Center),
            "Bmatrix" => (Some(("{", "}")), Align::Center),
            "vmatrix" => (Some(("|", "|")), Align::Center),
            "Vmatrix" => (Some(("‖", "‖")), Align::Center),
            "cases" => (Some(("{", "")), Align::Left),
            _ => return None,
        };
        let end = format!(r"\end{{{name}}}");
        let end = end.as_str();
        let matrix = fence.is_some();
        if !matrix && remaining.trim_start().starts_with('[') {
            return None;
        }
        self.remaining = remaining;
        if name == "array" {
            // Column specs only pick alignment and rules, which a terminal grid does not draw.
            self.remaining = self
                .remaining
                .trim_start()
                .strip_prefix('{')?
                .split_once('}')?
                .1;
        }
        let mut rows = Vec::new();
        let mut cells = Vec::new();
        let mut widths = Vec::<usize>::new();
        loop {
            self.remaining = self.remaining.trim_start();
            // A trailing row separator does not introduce an extra blank row.
            if let Some(remaining) = self
                .remaining
                .strip_prefix(end)
                .filter(|_| cells.is_empty())
            {
                self.remaining = remaining;
                break;
            }
            // Bound empty columns and rows as well as their eventual rendered size.
            if rows.len() == MAX_ROWS || cells.len() == 16 {
                return None;
            }
            let mut cell = self.sequence(SequenceEnd::Cell)?;
            if cell.rows.len() == 1 {
                cell.rows[0] = cell.rows[0].trim().to_owned();
            }
            if matrix && cell.width() == 0 {
                return None;
            }
            if widths.len() == cells.len() {
                widths.push(cell.width());
            } else {
                widths[cells.len()] = widths[cells.len()].max(cell.width());
            }
            cells.push(cell);
            if let Some(remaining) = self.remaining.strip_prefix('&') {
                self.remaining = remaining;
                continue;
            }
            if let Some(remaining) = self.remaining.strip_prefix(end) {
                self.remaining = remaining;
                rows.push(cells);
                break;
            }
            let next = self.remaining.strip_prefix(r"\\")?;
            self.remaining = if matrix {
                // Only an adjacent star or spacing option belongs to a matrix row break.
                next.strip_prefix('*').unwrap_or(next)
            } else {
                next.trim_start()
            };
            if let Some(spacing) = self.remaining.strip_prefix('[') {
                let (distance, remaining) = spacing.split_once(']')?;
                let number = [
                    "pt", "pc", "in", "bp", "cm", "mm", "dd", "cc", "sp", "em", "ex",
                ]
                .iter()
                .find_map(|unit| distance.trim().strip_suffix(unit))?;
                if !number.trim().parse::<f64>().ok()?.is_finite() {
                    return None;
                }
                // Physical TeX spacing has no terminal equivalent; retain the row break.
                self.remaining = remaining;
            }
            rows.push(std::mem::take(&mut cells));
        }
        let mut output = Vec::new();
        let mut layout_baseline = 0;
        let max_content_width = if matrix { MAX_COLUMNS - 4 } else { MAX_COLUMNS };
        for cells in rows {
            if matrix && cells.len() != widths.len() {
                return None;
            }
            let baseline = cells.iter().map(|cell| cell.baseline).max()?;
            if output.is_empty() {
                layout_baseline = baseline;
            }
            let height = cells
                .iter()
                .map(|cell| baseline + cell.rows.len() - cell.baseline)
                .max()?;
            if output.len() + height > MAX_ROWS {
                return None;
            }
            for line_index in 0..height {
                let mut line = String::new();
                for (index, cell) in cells.iter().enumerate() {
                    let text = line_index
                        .checked_sub(baseline - cell.baseline)
                        .and_then(|row| cell.rows.get(row))
                        .map(String::as_str)
                        .unwrap_or("");
                    // Align the cell rectangle, preserving numerator/denominator positions.
                    let leading = match align {
                        Align::Center => (widths[index] - cell.width()) / 2,
                        Align::Pairs if index % 2 == 0 => widths[index] - cell.width(),
                        _ => 0,
                    };
                    line.push_str(&" ".repeat(leading));
                    line.push_str(text);
                    line.push_str(&" ".repeat(widths[index] - leading - display_width(text)));
                    if index + 1 < cells.len() {
                        line.push_str(if !matrix && index % 2 == 0 { " " } else { "  " });
                    }
                }
                if display_width(&line) > max_content_width {
                    return None;
                }
                if align != Align::Center {
                    line.truncate(line.trim_end().len());
                }
                output.push(line);
            }
        }
        let Some((left, right)) = fence else {
            if output.is_empty() {
                return None;
            }
            return Some(Layout {
                rows: output,
                baseline: layout_baseline,
            });
        };
        self.has_matrix = true;
        let gap = |delimiter: &str| if delimiter.is_empty() { "" } else { " " };
        let baseline = output.len().checked_sub(1)? / 2;
        let rows = output
            .into_iter()
            .map(|line| format!("{}{line}{}", gap(left), gap(right)))
            .collect();
        Layout { rows, baseline }.fenced(left, right)
    }
}
