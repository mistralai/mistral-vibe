//! Styled characters wrapped into the option lines the browser boxes draw.

use ratatui::style::Style;
use ratatui::text::Span;
use unicode_width::UnicodeWidthChar;

/// A styled character, the unit the wrapper works on.
pub(crate) type Sc = (char, Style);

/// One rendered line of an option row.
pub struct VisualLine {
    /// The selectable row this line belongs to, for click routing.
    pub option: Option<usize>,
    pub highlighted: bool,
    pub spans: Vec<Span<'static>>,
}

impl VisualLine {
    /// A line that takes no cursor.
    pub(crate) fn plain(chars: &[Sc]) -> Self {
        Self::option(None, false, chars)
    }

    /// A line of `option`'s row, highlighted with it.
    pub(crate) fn option(option: Option<usize>, highlighted: bool, chars: &[Sc]) -> Self {
        Self {
            option,
            highlighted,
            spans: merge(chars),
        }
    }
}

/// Each row's lines from `lay_out(row, highlighted)`, tagged with the row when `selectable`; only the `selected` row highlights.
pub fn option_lines<R>(
    rows: &[R],
    selected: usize,
    selectable: impl Fn(&R) -> bool,
    mut lay_out: impl FnMut(&R, bool) -> Vec<Vec<Sc>>,
) -> Vec<VisualLine> {
    let mut out = Vec::new();
    for (index, row) in rows.iter().enumerate() {
        let option = selectable(row).then_some(index);
        let highlighted = index == selected && option.is_some();
        let lines = lay_out(row, highlighted).into_iter();
        out.extend(lines.map(|chars| VisualLine::option(option, highlighted, &chars)));
    }
    out
}

/// Keeps `\n` for `wrap` to break on; other control characters never render.
pub(crate) fn text(value: &str, style: Style) -> Vec<Sc> {
    value
        .chars()
        .filter(|character| *character == '\n' || !character.is_control())
        .map(|character| (character, style))
        .collect()
}

/// Hard-break on `\n` as Rich does, then word-wrap each line.
pub(crate) fn wrap(chars: &[Sc], width: usize) -> Vec<Vec<Sc>> {
    chars
        .split(|(character, _)| *character == '\n')
        .flat_map(|line| wrap_line(line, width))
        .collect()
}

/// Greedy word wrap keeping runs of spaces, so padded columns stay aligned; the run a line breaks on is dropped.
fn wrap_line(chars: &[Sc], width: usize) -> Vec<Vec<Sc>> {
    let width = width.max(1);
    let mut rows: Vec<Vec<Sc>> = Vec::new();
    let mut row: Vec<Sc> = Vec::new();
    let mut spaces: Vec<Sc> = Vec::new();
    for word in words(chars) {
        let is_space = word.first().is_some_and(|(character, _)| *character == ' ');
        if is_space {
            spaces = word;
            continue;
        }
        if !row.is_empty() && columns(&row) + columns(&spaces) + columns(&word) > width {
            rows.push(std::mem::take(&mut row));
        } else {
            row.append(&mut spaces);
        }
        spaces.clear();
        row.extend(word);
    }
    row.append(&mut spaces);
    rows.push(row);
    rows
}

/// Terminal columns a run occupies, so wide glyphs wrap by the cells they fill.
pub(crate) fn columns(chars: &[Sc]) -> usize {
    chars
        .iter()
        .map(|(character, _)| character.width().unwrap_or(0))
        .sum()
}

/// Split into alternating runs of spaces and non-spaces.
fn words(chars: &[Sc]) -> Vec<Vec<Sc>> {
    let mut words: Vec<Vec<Sc>> = Vec::new();
    for &(character, style) in chars {
        let space = character == ' ';
        match words.last_mut() {
            Some(word) if (word[0].0 == ' ') == space => word.push((character, style)),
            _ => words.push(vec![(character, style)]),
        }
    }
    words
}

/// Wrap with a hanging indent, folding words longer than a line (Rich `overflow=fold`); an indent deeper than half the line is cut to half, so text always shows.
pub(crate) fn wrap_indented(line: &str, style: Style, width: usize) -> Vec<Vec<Sc>> {
    let body = line.trim_start_matches(' ');
    let depth = (line.len() - body.len()).min(width / 2);
    let indent = text(&" ".repeat(depth), style);
    let room = width.saturating_sub(depth).max(1);
    wrap_folded(&text(body, style), room)
        .into_iter()
        .map(|row| [indent.clone(), row].concat())
        .collect()
}

/// Word-wrap `chars` to `width`, folding a word longer than a line, such as a path, instead of letting it run past the edge.
pub(crate) fn wrap_folded(chars: &[Sc], width: usize) -> Vec<Vec<Sc>> {
    let room = width.max(1);
    wrap(chars, room)
        .into_iter()
        .flat_map(|row| fold(row, room))
        .collect()
}

/// Split a row into chunks of at most `room` terminal columns, so wide glyphs fold too.
fn fold(row: Vec<Sc>, room: usize) -> Vec<Vec<Sc>> {
    let mut out = vec![Vec::new()];
    let mut used = 0;
    for sc in row {
        let width = sc.0.width().unwrap_or(0);
        if used + width > room && used > 0 {
            out.push(Vec::new());
            used = 0;
        }
        if let Some(chunk) = out.last_mut() {
            chunk.push(sc);
        }
        used += width;
    }
    out
}

/// Merge consecutive same-style characters into spans.
pub(crate) fn merge(chars: &[Sc]) -> Vec<Span<'static>> {
    let mut spans: Vec<Span<'static>> = Vec::new();
    let mut buffer = String::new();
    let mut style: Option<Style> = None;
    for &(character, current) in chars {
        if style != Some(current) {
            if let Some(previous) = style {
                spans.push(Span::styled(std::mem::take(&mut buffer), previous));
            }
            style = Some(current);
        }
        buffer.push(character);
    }
    if let Some(style) = style {
        spans.push(Span::styled(buffer, style));
    }
    spans
}

#[cfg(test)]
mod tests;
