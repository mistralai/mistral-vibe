//! Bracket objects (`i(`, `a{`, `i[`, `a<`...), ported from Vim's `current_block`.

use super::walk::{Step, Walk};
use super::{Failed, Found};
use crate::utils::input_edit::line_bounds;
use crate::vim::VisualKind;

/// Whether `at` is on its line's indent (Vim's `inindent(1)`).
fn in_indent(input: &str, at: usize) -> bool {
    let start = line_bounds(input, at).0;
    let indent = input[start..]
        .bytes()
        .take_while(|&b| b == b' ' || b == b'\t')
        .count();
    indent > at - start
}

/// Whether an odd number of backslashes ends `line`, so they escape what follows.
fn escapes(line: &[u8]) -> bool {
    line.iter().rev().take_while(|&&b| b == b'\\').count() % 2 == 1
}

/// Vim's `findmatchlimit` with a bracket to find: the first `target` bracket before `at` (`backward`) or after it,
/// skipping the pairs that `nest` opens on the way; a bracket escaped with a backslash counts for neither. With
/// `quotes` (Vim's default `'cpoptions'`), brackets in double-quoted strings and in `'x'` or `'\x'` character
/// literals are skipped too, but only on lines with an even number of double quotes; without (`'cpoptions'` `%`,
/// which `current_block` sets for its first search), quotes mean nothing.
fn matching(
    input: &str,
    at: usize,
    (target, nest): (char, char),
    backward: bool,
    quotes: bool,
) -> Option<usize> {
    let bytes = input.as_bytes();
    let (mut line_start, mut line_end) = line_bounds(input, at);
    let mut pos = at;
    let mut depth = 0usize;
    let mut strings = Quotes::default();
    loop {
        if backward && pos == line_start {
            pos = line_start.checked_sub(1)?;
            (line_start, line_end) = line_bounds(input, pos);
            strings.smart = None;
        } else if backward {
            pos = input[..pos].char_indices().next_back()?.0;
        } else if pos == line_end {
            pos = (line_end < input.len()).then_some(line_end + 1)?;
            (line_start, line_end) = line_bounds(input, pos);
            strings.smart = None;
        } else {
            pos += input[pos..].chars().next()?.len_utf8();
        }
        let line = &bytes[line_start..line_end];
        let col = pos - line_start;
        let smart = match strings.smart {
            Some(smart) => smart,
            None => {
                let smart = quotes
                    && strings.count_line(input, line_start, col + usize::from(backward), backward);
                strings.smart = Some(smart);
                smart
            }
        };
        strings.started_inside.get_or_insert(false);
        let Some(c) = input[pos..line_end].chars().next() else {
            // A line end not escaped with a backslash closes any string.
            if !line.last().is_some_and(|&b| b == b'\\') || col == 0 {
                (strings.inside, strings.started_inside) = (false, Some(false));
            }
            continue;
        };
        if c == '"' {
            if smart && !escapes(&line[..col]) {
                (strings.inside, strings.started_inside) = (!strings.inside, Some(false));
            }
            continue;
        }
        if c == '\'' && quotes {
            let skip = match backward {
                true if col > 1 && line[col - 2] == b'\'' => Some(pos - 2),
                true if col > 2 && line[col - 2] == b'\\' && line[col - 3] == b'\'' => {
                    Some(pos - 3)
                }
                true => None,
                false
                    if line.get(col + 1) == Some(&b'\\')
                        && line.get(col + 2).is_some()
                        && line.get(col + 3) == Some(&b'\'') =>
                {
                    Some(pos + 3)
                }
                false if line.get(col + 1).is_some() && line.get(col + 2) == Some(&b'\'') => {
                    Some(pos + 2)
                }
                false => None,
            };
            pos = skip.unwrap_or(pos);
            continue;
        }
        if (c != target && c != nest)
            || (strings.inside && strings.started_inside != Some(true))
            || escapes(&line[..col])
        {
            continue;
        }
        if c == nest {
            depth += 1;
        } else if depth == 0 {
            return Some(pos);
        } else {
            depth -= 1;
        }
    }
}

/// Vim's `findmatchlimit` string state: `inquote`, `start_in_quotes` (`None` is `MAYBE`) and `do_quotes`, whether
/// double quotes delimit strings on the current line (`None` until counted there).
#[derive(Default)]
struct Quotes {
    inside: bool,
    started_inside: Option<bool>,
    smart: Option<bool>,
}

impl Quotes {
    /// The quote count Vim makes on reaching the line at `line_start`: whether its double quotes (not escaped, not
    /// in `'"'`) are even, so they delimit strings. An odd count still counts when this line or the one before
    /// ends with a backslash, which continues a string across lines; the state then guesses whether the search
    /// starts inside one, from the quotes before byte `start` of the line.
    fn count_line(&mut self, input: &str, line_start: usize, start: usize, backward: bool) -> bool {
        let line = &input.as_bytes()[line_start..line_bounds(input, line_start).1];
        // Vim counts from -1, so `count & 1` is 1 for an even number of quotes.
        let mut count: i64 = -1;
        let mut at_start: i64 = -1;
        let mut i = 0;
        while i < line.len() {
            if i == start {
                at_start = count & 1;
            }
            if line[i] == b'"'
                && (i == 0 || line[i - 1] != b'\'' || line.get(i + 1) != Some(&b'\''))
            {
                count += 1;
            }
            if line[i] == b'\\' && i + 1 < line.len() {
                i += 1;
            }
            i += 1;
        }
        if count & 1 == 1 {
            return true;
        }
        self.inside = false;
        let mut smart = false;
        if line.last() == Some(&b'\\') {
            smart = true;
            match self.started_inside {
                None => (self.inside, self.started_inside) = (true, Some(true)),
                Some(_) if backward => self.inside = true,
                Some(_) => {}
            }
        }
        let previous = line_start
            .checked_sub(1)
            .map(|end| &input.as_bytes()[line_bounds(input, end).0..end]);
        if previous.and_then(<[u8]>::last) == Some(&b'\\') {
            smart = true;
            match self.started_inside {
                None => {
                    self.inside = at_start != 0;
                    if self.inside {
                        self.started_inside = Some(true);
                    }
                }
                Some(_) if !backward => self.inside = true,
                Some(_) => {}
            }
        }
        smart
    }
}

/// Vim's `current_block`: the `count`th block of `open` and `close` around the caret, or the next one after it,
/// with its brackets when `around`. In Visual mode (`anchor`), a selection already covering a block grows to
/// the block around it.
pub(super) fn current(
    input: &str,
    cursor: usize,
    anchor: Option<usize>,
    around: bool,
    (open, close): (char, char),
    count: usize,
) -> Result<Found, Failed> {
    let failed = Failed {
        anchor: anchor.unwrap_or(cursor),
        caret: cursor,
    };
    let walk = |at| Walk {
        input,
        at,
        big: false,
    };
    let (mut old_start, mut old_end) = (cursor, cursor);
    let mut at = cursor;
    match anchor {
        Some(anchor) if anchor < cursor => {
            old_start = anchor;
            at = anchor;
        }
        Some(anchor) if anchor > cursor => old_end = anchor,
        // From the caret alone, `{` skips the indent, and starting on the opening bracket takes its block.
        _ => {
            if open == '{' {
                let mut skip = walk(at);
                while in_indent(input, skip.at) && skip.inc() == Step::Char {}
                at = skip.at;
            }
            if input[at..].starts_with(open) {
                at += open.len_utf8();
            }
        }
    }
    let visual = anchor.is_some();
    let mut start = match matching(input, at, (open, close), true, false) {
        Some(_) => (0..count).try_fold(at, |at, _| matching(input, at, (open, close), true, false)),
        None => (0..count).try_fold(at, |at, _| matching(input, at, (open, close), false, false)),
    }
    .ok_or(failed)?;
    let mut close_at = matching(input, start, (close, open), false, true).ok_or(failed)?;
    let mut end = close_at;
    let mut sol = false;
    if !around {
        loop {
            let mut inner = walk(start);
            inner.incl();
            let mut last = walk(close_at);
            sol = last.col0();
            last.decl();
            while in_indent(input, last.at) {
                sol = true;
                if last.decl() != Step::Char {
                    break;
                }
            }
            (start, end) = (inner.at, last.at);
            // An empty block selects nothing in Visual mode.
            if visual && start == close_at {
                return Err(failed);
            }
            // A Visual selection that already covers the inside grows to the block around it.
            if visual && start >= old_start && old_end >= end && start != end {
                let mut before = walk(old_start);
                before.decl();
                start = matching(input, before.at, (open, close), true, true).ok_or(failed)?;
                close_at = matching(input, start, (close, open), false, true).ok_or(failed)?;
                continue;
            }
            break;
        }
    }
    let mut last = walk(end);
    let inclusive = match visual {
        true => {
            // A closing bracket alone on its line takes the line break before it.
            if sol && !last.at_end() {
                last.inc();
            }
            true
        }
        false if sol => {
            last.incl();
            false
        }
        false if start <= end => true,
        // Nothing between the brackets: the operator takes nothing.
        false => {
            last.at = start;
            false
        }
    };
    Ok(Found {
        start,
        end: last.at,
        inclusive,
        kind: Some(VisualKind::Char),
    })
}
