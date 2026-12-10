//! Bounded Unicode layout for a small TeX math subset; anything else is left unrendered.

use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

mod command;
mod fence;
mod font;
mod grid;
mod script;
mod structured;
mod symbols;

use script::Base;

fn display_width(text: &str) -> usize {
    text.width()
}

const MAX_ROWS: usize = 16;
const MAX_COLUMNS: usize = 256;

struct Layout {
    rows: Vec<String>,
    baseline: usize,
}

impl Layout {
    fn text(text: impl Into<String>) -> Self {
        Self {
            rows: vec![text.into()],
            baseline: 0,
        }
    }

    fn width(&self) -> usize {
        self.rows
            .iter()
            .map(|row| display_width(row))
            .max()
            .unwrap_or_default()
    }

    fn join(self, right: Self) -> Option<Self> {
        let baseline = self.baseline.max(right.baseline);
        let height = (baseline + self.rows.len() - self.baseline)
            .max(baseline + right.rows.len() - right.baseline);
        // Separate tall neighbors whose rows would run together, such as two fractions' numerators.
        let left_width = self.width();
        let touching = (0..height).any(|index| {
            let left = index
                .checked_sub(baseline - self.baseline)
                .and_then(|i| self.rows.get(i));
            let next = index
                .checked_sub(baseline - right.baseline)
                .and_then(|i| right.rows.get(i));
            matches!((left, next), (Some(left), Some(next))
                if display_width(left) == left_width
                    && !left.ends_with(' ')
                    && next.starts_with(|ch: char| !ch.is_whitespace()))
        });
        let width =
            left_width + usize::from(self.rows.len() > 1 && right.rows.len() > 1 && touching);
        if height > MAX_ROWS || width + right.width() > MAX_COLUMNS {
            return None;
        }
        let mut rows = vec![String::new(); height];
        for (index, row) in rows.iter_mut().enumerate() {
            if let Some(left) = index
                .checked_sub(baseline - self.baseline)
                .and_then(|i| self.rows.get(i))
            {
                row.push_str(left);
            }
            row.push_str(&" ".repeat(width - display_width(row)));
            if let Some(right) = index
                .checked_sub(baseline - right.baseline)
                .and_then(|i| right.rows.get(i))
            {
                row.push_str(right);
            }
        }
        Some(Self { rows, baseline })
    }

    fn single(&self) -> Option<&str> {
        (self.rows.len() == 1).then(|| self.rows[0].as_str())
    }
}

#[derive(Debug, PartialEq)]
pub(super) struct RenderedMath {
    pub(super) text: String,
    /// Spatial layouts must fit in full, including single-row matrices.
    pub(super) required_width: Option<usize>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum MathMode {
    Inline,
    Display,
    NestedDisplay,
}

pub(super) fn render(source: &str, mode: MathMode) -> Option<RenderedMath> {
    let mut parser = MathParser {
        remaining: source.trim(),
        depth: 0,
        mode,
        stack_annotations: mode != MathMode::Inline,
        in_script: false,
        has_matrix: false,
    };
    let result = parser.sequence(SequenceEnd::Input)?;
    (!result.rows.iter().all(|row| row.trim().is_empty())).then(|| RenderedMath {
        required_width: (parser.has_matrix || result.rows.len() > 1).then(|| result.width()),
        text: result.rows.join("\n"),
    })
}

struct MathParser<'a> {
    remaining: &'a str,
    depth: usize,
    mode: MathMode,
    stack_annotations: bool,
    in_script: bool,
    has_matrix: bool,
}

#[derive(Clone, Copy, PartialEq)]
enum SequenceEnd {
    Input,
    Group,
    Cell,
    Right,
}

impl MathParser<'_> {
    fn take(&mut self) -> Option<char> {
        let ch = self.remaining.chars().next()?;
        self.remaining = &self.remaining[ch.len_utf8()..];
        Some(ch)
    }

    fn sequence(&mut self, end: SequenceEnd) -> Option<Layout> {
        if self.depth >= 32 {
            return None;
        }
        self.depth += 1;
        let mut result = Layout::text("");
        // The last atom stays apart until no more scripts can attach to it.
        let mut last: Option<(Layout, Option<Base>)> = None;
        let mut scripts = 0;
        let mut space = false;
        let mut after_operator = false;
        let mut after_tall = false;
        while let Some(ch) = self.remaining.chars().next() {
            let remaining = self.remaining.trim_start();
            if end == SequenceEnd::Cell
                && (remaining.starts_with(['&', '}'])
                    || remaining.starts_with(r"\\")
                    || remaining.starts_with(r"\end{"))
                || end == SequenceEnd::Right && closes_left(remaining)
            {
                self.remaining = remaining;
                self.depth -= 1;
                return flush(result, last);
            }
            if ch == '}' {
                if end != SequenceEnd::Group {
                    return None;
                }
                self.take();
                self.depth -= 1;
                return flush(result, last);
            }
            if ch.is_whitespace() {
                self.remaining = remaining;
                space = true;
                continue;
            }
            if ch == '^' || ch == '_' {
                let script = if ch == '^' { 1 } else { 2 };
                if scripts & script != 0 {
                    return None;
                }
                scripts |= script;
                self.take();
                // Like TeX, a script with nothing before it sits on an empty base, as in `10$^{-3}$`.
                let (atom, base) =
                    last.get_or_insert_with(|| (Layout::text(""), Some(Base::Text { edge: 0 })));
                self.script(atom, base.as_mut()?, ch == '^')?;
                space = false;
                continue;
            }
            scripts = 0;
            let name = command_name(self.remaining);
            let operator = symbols::operator(name).is_some() || name == "operatorname";
            let atom = self.atom()?;
            if atom.rows.iter().all(String::is_empty) {
                // `{}` is an empty base of its own; switches such as `\limits` keep the previous one.
                if name.is_empty() {
                    result = flush(result, last.take())?;
                    last = Some((atom, Some(Base::Text { edge: 0 })));
                }
                continue;
            }
            result = flush(result, last.take())?;
            let tall = atom.rows.len() > 1;
            let prev = result.rows[result.baseline]
                .graphemes(/*is_extended*/ true)
                .next_back()
                .and_then(|grapheme| grapheme.chars().next());
            let next = atom.rows[atom.baseline].chars().next();
            let spaced = match (prev, next) {
                (Some(prev), Some(next)) if !prev.is_whitespace() && !next.is_whitespace() => {
                    (space || after_operator)
                        && (tall
                            || after_tall
                            || symbols::spaced(prev, next, space, after_operator, operator))
                }
                _ => false,
            };
            if spaced {
                result = result.join(Layout::text(" "))?;
            }
            space = false;
            // Only these commands end in their own bracket or box; a group, or a font around one, may end in a part's.
            let closed = matches!(
                name,
                "left" | "begin" | "boxed" | "sqrt" | "binom" | "dbinom" | "tbinom"
            ) && atom.rows[0]
                .chars()
                .next_back()
                .is_some_and(|ch| "⎞⎤⎫⎥│‖┐".contains(ch));
            let single_grapheme = atom
                .single()
                .is_some_and(|text| text.graphemes(/*is_extended*/ true).count() == 1);
            let edge = atom.width();
            // A compound base, such as a group, would take the script for only its last atom.
            let base = if tall && closed {
                Some(Base::Rows { edge })
            } else if tall {
                Some(Base::Bare)
            } else if single_grapheme || operator || name == "left" {
                Some(Base::Text { edge })
            } else {
                None
            };
            last = Some((atom, base));
            after_operator = operator;
            after_tall = tall;
        }
        self.depth -= 1;
        if end != SequenceEnd::Input {
            return None;
        }
        flush(result, last)
    }

    fn argument(&mut self) -> Option<Layout> {
        self.remaining = self.remaining.trim_start();
        if self.remaining.starts_with(['^', '_']) {
            return None;
        }
        self.atom()
    }

    fn atom(&mut self) -> Option<Layout> {
        if self.depth >= 32 {
            return None;
        }
        self.depth += 1;
        let result = self.atom_inner();
        self.depth -= 1;
        result
    }

    fn atom_inner(&mut self) -> Option<Layout> {
        let ch = self.take()?;
        match ch {
            '{' => self.sequence(SequenceEnd::Group),
            '\\' => self.command(),
            '^' | '_' | '}' | '$' | '%' | '#' | '&' | '`' => None,
            ch if ch.is_whitespace() => {
                self.remaining = self.remaining.trim_start();
                Some(Layout::text(" "))
            }
            ch if ch.is_control() => None,
            ch => Some(Layout::text(ch.to_string())),
        }
    }
}

fn flush(result: Layout, last: Option<(Layout, Option<Base>)>) -> Option<Layout> {
    match last {
        Some((atom, _)) => result.join(atom),
        None => Some(result),
    }
}

fn command_name(source: &str) -> &str {
    let Some(rest) = source.strip_prefix('\\') else {
        return "";
    };
    &rest[..rest.bytes().take_while(u8::is_ascii_alphabetic).count()]
}

fn closes_left(source: &str) -> bool {
    source
        .strip_prefix(r"\right")
        .is_some_and(|rest| !rest.starts_with(|ch: char| ch.is_ascii_alphabetic()))
}
