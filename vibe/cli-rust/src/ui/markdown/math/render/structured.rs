//! Display operators with limits, annotations, boxes and underbraces, centered on their base.

use super::{display_width, Layout, MathMode, MathParser, SequenceEnd, MAX_COLUMNS, MAX_ROWS};

pub(super) enum AnnotationPosition {
    Above,
    Below,
}

impl Layout {
    pub(super) fn annotated(self, annotation: Self, position: AnnotationPosition) -> Option<Self> {
        let width = self.width().max(annotation.width());
        if self.rows.len() + annotation.rows.len() > MAX_ROWS || width > MAX_COLUMNS {
            return None;
        }
        let baseline = match position {
            AnnotationPosition::Above => self.baseline + annotation.rows.len(),
            AnnotationPosition::Below => self.baseline,
        };
        let parts = match position {
            AnnotationPosition::Above => [annotation, self],
            AnnotationPosition::Below => [self, annotation],
        };
        let mut rows = Vec::new();
        for part in parts {
            let padding = " ".repeat((width - part.width()) / 2);
            rows.extend(part.rows.into_iter().map(|row| format!("{padding}{row}")));
        }
        Some(Self { rows, baseline })
    }
}

impl MathParser<'_> {
    // Single-line child layouts retain compact limits without flattening nested fractions.
    pub(super) fn compact_argument(&mut self) -> Option<Layout> {
        let stack_annotations = self.stack_annotations;
        self.stack_annotations = false;
        let argument = self.argument();
        self.stack_annotations = stack_annotations;
        argument
    }

    pub(super) fn display_operator(&mut self, symbol: &str) -> Option<Layout> {
        let mut lower = None;
        let mut upper = None;
        loop {
            let remaining = self.remaining.trim_start();
            let remaining = [r"\limits", r"\nolimits"]
                .iter()
                .find_map(|switch| remaining.strip_prefix(switch))
                .unwrap_or(remaining)
                .trim_start();
            let limit = match remaining.chars().next() {
                Some('_') => &mut lower,
                Some('^') => &mut upper,
                _ => break,
            };
            if limit.is_some() {
                return None;
            }
            self.remaining = &remaining[1..];
            *limit = Some(self.compact_argument()?);
        }
        // Fix the shared width before centering either limit to avoid cumulative rounding.
        let width = lower
            .iter()
            .chain(&upper)
            .map(Layout::width)
            .max()
            .unwrap_or(1)
            .max(1);
        let mut base = Layout::text(format!("{symbol:^width$}"));
        if let Some(lower) = lower {
            base = base.annotated(lower, AnnotationPosition::Below)?;
        }
        if let Some(upper) = upper {
            base = base.annotated(upper, AnnotationPosition::Above)?;
        }
        Some(base)
    }

    pub(super) fn structured_command(&mut self, name: &str) -> Option<Layout> {
        match name {
            "begin" => self.grid(),
            "boxed" => {
                if self.mode == MathMode::Inline {
                    return None;
                }
                let inner = self.argument()?;
                let width = inner.width();
                if inner.rows.len() + 2 > MAX_ROWS || width + 4 > MAX_COLUMNS {
                    return None;
                }
                let border = "─".repeat(width + 2);
                let mut rows = vec![format!("┌{border}┐")];
                for row in &inner.rows {
                    let padding = " ".repeat(width - display_width(row));
                    rows.push(format!("│ {row}{padding} │"));
                }
                rows.push(format!("└{border}┘"));
                Some(Layout {
                    rows,
                    baseline: inner.baseline + 1,
                })
            }
            "underset" | "overset" => {
                let annotation = self.compact_argument()?;
                let base = self.argument()?;
                if self.stack_annotations {
                    let position = if name == "underset" {
                        AnnotationPosition::Below
                    } else {
                        AnnotationPosition::Above
                    };
                    return base.annotated(annotation, position);
                }
                let annotation = annotation.single()?;
                let base = base.single()?;
                let marker = if name == "underset" { '_' } else { '^' };
                // Parenthesize the base so an annotation cannot attach to only its last atom.
                Some(Layout::text(format!("({base}){marker}{{{annotation}}}")))
            }
            "underbrace" | "overbrace" => {
                let over = name == "overbrace";
                if self.mode != MathMode::Display || !self.stack_annotations {
                    return None;
                }
                self.remaining = self.remaining.trim_start();
                if !self.remaining.starts_with('{') {
                    return None;
                }
                let expression = self.compact_argument()?;
                let expression = expression.single()?.trim();
                let marker = if over { '^' } else { '_' };
                self.remaining = self
                    .remaining
                    .trim_start()
                    .strip_prefix(marker)?
                    .trim_start();
                if !self.remaining.starts_with('{') {
                    return None;
                }
                let label = self.compact_argument()?;
                let label = label.single()?.trim();
                let width = display_width(expression);
                let label_width = display_width(label);
                if width == 0 || label_width == 0 {
                    return None;
                }
                // Use the same left-center column for the marker tip and the label.
                let tip = (width - 1) / 2;
                let label_center = (label_width - 1) / 2;
                let expression_padding = label_center.saturating_sub(tip);
                let label_padding = tip.saturating_sub(label_center);
                if (expression_padding + width).max(label_padding + label_width) > MAX_COLUMNS {
                    return None;
                }
                let marker = match width {
                    1 => "┬".to_owned(),
                    2 => "└┘".to_owned(),
                    _ => format!(
                        "└{}┬{}┘",
                        "─".repeat((width - 3) / 2),
                        "─".repeat((width - 2) / 2)
                    ),
                };
                let marker = if over {
                    marker.replace('└', "┌").replace('┘', "┐").replace('┬', "┴")
                } else {
                    marker
                };
                let padding = " ".repeat(expression_padding);
                let mut rows = vec![
                    format!("{padding}{expression}"),
                    format!("{padding}{marker}"),
                    format!("{}{label}", " ".repeat(label_padding)),
                ];
                if over {
                    rows.reverse();
                }
                Some(Layout {
                    rows,
                    baseline: if over { 2 } else { 0 },
                })
            }
            "substack" => {
                self.remaining = self.remaining.trim_start().strip_prefix('{')?;
                let mut rows = Vec::new();
                loop {
                    if rows.len() == MAX_ROWS {
                        return None;
                    }
                    self.remaining = self.remaining.trim_start();
                    let row = self.sequence(SequenceEnd::Cell)?;
                    rows.push(row.single()?.trim().to_owned());
                    if let Some(remaining) = self.remaining.strip_prefix('}') {
                        self.remaining = remaining;
                        break;
                    }
                    self.remaining = self.remaining.strip_prefix(r"\\")?;
                }
                if self.mode == MathMode::Inline || self.in_script {
                    return Some(Layout::text(format!("({})", rows.join("; "))));
                }
                let width = rows.iter().map(|row| display_width(row)).max()?;
                let rows = rows
                    .into_iter()
                    .map(|row| format!("{}{row}", " ".repeat((width - display_width(&row)) / 2)))
                    .collect();
                Some(Layout { rows, baseline: 0 })
            }
            _ => None,
        }
    }
}
