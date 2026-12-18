//! Quote objects (`i"`, `a'`, `` i` ``...), ported from Vim's `current_quote`: they stay on the caret's line,
//! where a backslash escapes a quote (`'quoteescape'`).

use super::{Failed, Found};
use crate::utils::input_edit::line_bounds;
use crate::vim::VisualKind;

/// The byte at `col` of `line`, or Vim's NUL past its end.
fn byte(line: &str, col: usize) -> u8 {
    line.as_bytes().get(col).copied().unwrap_or(0)
}

fn white(line: &str, col: usize) -> bool {
    matches!(byte(line, col), b' ' | b'\t')
}

/// The column after the character at `col`.
fn next(line: &str, col: usize) -> usize {
    col + line[col..].chars().next().map_or(1, char::len_utf8)
}

/// The column of the character before `col`.
fn prev(line: &str, col: usize) -> usize {
    line[..col].char_indices().next_back().map_or(0, |(i, _)| i)
}

/// Vim's `find_next_quote`: the first `quote` from `col`, skipping escaped ones when `escape`.
fn next_quote(line: &str, mut col: usize, quote: u8, escape: bool) -> Option<usize> {
    loop {
        let c = *line.as_bytes().get(col)?;
        if escape && c == b'\\' {
            col += 1;
            line.as_bytes().get(col)?;
        } else if c == quote {
            return Some(col);
        }
        col = next(line, col);
    }
}

/// Vim's `find_prev_quote`: the last `quote` before `col`, skipping escaped ones when `escape`, else 0.
fn prev_quote(line: &str, mut col: usize, quote: u8, escape: bool) -> usize {
    let bytes = line.as_bytes();
    while col > 0 {
        col = prev(line, col);
        let backslashes = match escape {
            true => bytes[..col]
                .iter()
                .rev()
                .take_while(|&&b| b == b'\\')
                .count(),
            false => 0,
        };
        if backslashes % 2 == 1 {
            col -= backslashes;
        } else if bytes[col] == quote {
            break;
        }
    }
    col
}

/// Vim's `current_quote`: the quoted text around or after the caret, with its quotes and the blanks after it
/// (else before it) when `around`, or with its quotes when `count` is 2 or more. In Visual mode (`anchor`, on
/// the caret's line) it grows the selection to the next quoted text.
pub(super) fn current(
    input: &str,
    cursor: usize,
    anchor: Option<usize>,
    around: bool,
    quote: char,
    count: usize,
) -> Result<Found, Failed> {
    let failed = Failed {
        anchor: anchor.unwrap_or(cursor),
        caret: cursor,
    };
    let (home, end) = line_bounds(input, cursor);
    let line = &input[home..end];
    let at = |col| byte(line, col);
    let q = quote as u8;
    let caret = cursor - home;
    let visual = match anchor {
        Some(anchor) if line_bounds(input, anchor).0 != home => return Err(failed),
        anchor => anchor.map(|anchor| anchor - home),
    };
    let before = visual.is_some_and(|v| v < caret);
    let empty = visual.is_none_or(|v| v == caret);
    let (mut inside, mut selected) = (false, false);
    let mut col_start = caret;
    let mut col_end;
    if let Some(v) = visual.filter(|_| !empty) {
        // Whether the selection spans exactly the text inside quotes, and whether it holds a quote.
        let (lo, hi) = match before {
            true => (v, caret),
            false => (caret, v),
        };
        inside = lo > 0 && at(lo - 1) == q && at(hi) != 0 && at(hi + 1) == q;
        selected = (lo..=hi).take_while(|&i| at(i) != 0).any(|i| at(i) == q);
    }
    if !empty && at(col_start) == q {
        // On a quote with a selection: take the next quoted text.
        if before {
            col_start = next_quote(line, col_start + 1, q, false).ok_or(failed)?;
            match next_quote(line, col_start + 1, q, true) {
                Some(close) => col_end = close,
                None => (col_start, col_end) = (caret, col_start),
            }
        } else {
            col_end = prev_quote(line, col_start, q, false);
            if at(col_end) != q {
                return Err(failed);
            }
            col_start = prev_quote(line, col_end, q, true);
            if at(col_start) != q {
                (col_start, col_end) = (col_end, caret);
            }
        }
    } else if at(col_start) == q || !empty {
        // Opening or closing quote? Pair the quotes from the line's start to find out.
        let first = match visual.filter(|_| !empty) {
            None => col_start,
            Some(_) if before => next_quote(line, col_start, q, false).ok_or(failed)?,
            Some(_) => prev_quote(line, col_start, q, false),
        };
        col_start = 0;
        loop {
            col_start = next_quote(line, col_start, q, false).ok_or(failed)?;
            if col_start > first {
                return Err(failed);
            }
            col_end = next_quote(line, col_start + 1, q, true).ok_or(failed)?;
            if first <= col_end {
                break;
            }
            col_start = col_end + 1;
        }
    } else {
        // The quote before the caret, else the first one after it, opens the text.
        col_start = prev_quote(line, col_start, q, true);
        if at(col_start) != q {
            col_start = next_quote(line, col_start, q, false).ok_or(failed)?;
        }
        col_end = next_quote(line, col_start + 1, q, true).ok_or(failed)?;
    }
    if around {
        if white(line, col_end + 1) {
            while white(line, col_end + 1) {
                col_end += 1;
            }
        } else {
            while col_start > 0 && white(line, col_start - 1) {
                col_start -= 1;
            }
        }
    }
    // After `vi"` another `i"` takes the quotes, and so does `v2i"`.
    if !around && count < 2 && (empty || !inside) {
        col_start += 1;
    }
    let mut new_anchor = visual;
    if let Some(v) = visual {
        let starts_off_quote = at(v) != q && (v == 0 || at(v - 1) != q);
        if empty || (before && !selected && (inside || starts_off_quote)) {
            new_anchor = Some(col_start);
        }
    }
    let mut last = col_end;
    let mut inclusive = false;
    if around || count > 1 || (!empty && inside) {
        last = next(line, last);
        inclusive = at(last) == 0;
    }
    let (start, last) = match visual {
        None => (col_start, last),
        Some(_) if empty || before => (new_anchor.unwrap_or(col_start), prev(line, last)),
        // The caret is at the selection's start: it moves to the text's start, the anchor to its end.
        Some(v) => {
            let ends_off_quote = at(v) != q && (at(v) == 0 || at(v + 1) != q);
            let anchor = match inside || (!selected && ends_off_quote) {
                true => prev(line, last),
                false => new_anchor.unwrap_or(v),
            };
            (anchor, col_start)
        }
    };
    Ok(Found {
        start: home + start,
        end: home + last,
        inclusive,
        kind: Some(VisualKind::Char),
    })
}
