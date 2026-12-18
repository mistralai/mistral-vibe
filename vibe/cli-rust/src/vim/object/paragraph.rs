//! Paragraph objects (`ip`, `ap`), ported from Vim's `current_par`: whole lines, where blank lines separate
//! paragraphs.

use super::{Failed, Found};
use crate::vim::VisualKind;

/// Vim's default `'paragraphs'` and `'sections'`: nroff macros, after a `.` at a line's start, that start a paragraph.
const PARAGRAPHS: &[u8] = b"IPLPPPQPP TPHPLIPpLpItpplpipbp";
const SECTIONS: &[u8] = b"SHNHH HUnhsh";

/// The composer text as lines numbered from 1, like Vim's buffer.
struct Lines<'a> {
    input: &'a str,
    starts: Vec<usize>,
}

impl<'a> Lines<'a> {
    fn new(input: &'a str) -> Self {
        let breaks = input.match_indices('\n').map(|(i, _)| i + 1);
        Self {
            input,
            starts: std::iter::once(0).chain(breaks).collect(),
        }
    }

    fn last(&self) -> usize {
        self.starts.len()
    }

    /// The line holding byte offset `at`.
    fn number(&self, at: usize) -> usize {
        self.starts.partition_point(|&start| start <= at)
    }

    fn start(&self, line: usize) -> usize {
        self.starts[line - 1]
    }

    fn text(&self, line: usize) -> &'a str {
        let end = self
            .starts
            .get(line)
            .map_or(self.input.len(), |&next| next - 1);
        &self.input[self.start(line)..end]
    }

    /// Vim's `linewhite`: only blanks.
    fn white(&self, line: usize) -> bool {
        self.text(line).bytes().all(|b| b == b' ' || b == b'\t')
    }

    /// Vim's `startPS(line, NUL, FALSE)`: an empty line, a form feed, or a paragraph or section macro.
    fn starts_paragraph(&self, line: usize) -> bool {
        let text = self.text(line).as_bytes();
        match text.first() {
            None | Some(b'\x0c') => true,
            Some(b'.') => in_macro(SECTIONS, &text[1..]) || in_macro(PARAGRAPHS, &text[1..]),
            Some(_) => false,
        }
    }
}

/// Vim's `inmacro`: whether `name` starts with one of the two-character macros of `macros`, where a space in a
/// macro also matches the name's end.
fn in_macro(macros: &[u8], name: &[u8]) -> bool {
    let at = |i: usize| name.get(i).copied().unwrap_or(0);
    macros.chunks(2).any(|pair| {
        let (first, second) = (pair[0], pair.get(1).copied().unwrap_or(0));
        (first == at(0) || (first == b' ' && matches!(at(0), 0 | b' ')))
            && (second == at(1)
                || (matches!(second, 0 | b' ') && (at(0) == 0 || matches!(at(1), 0 | b' '))))
    })
}

/// Vim's `current_par`: `count` paragraphs from the caret's, with the blank lines after them (else before them)
/// when `around`; a run of blank lines counts as a paragraph. In Visual mode (`visual` holds the selection's kind
/// and anchor) a selection over several lines grows by `count` paragraphs.
pub(super) fn current(
    input: &str,
    cursor: usize,
    visual: Option<(VisualKind, usize)>,
    around: bool,
    count: usize,
) -> Result<Found, Failed> {
    let lines = Lines::new(input);
    let last = lines.last();
    let caret_line = lines.number(cursor);
    if let Some((_, anchor)) = visual {
        if lines.number(anchor) != caret_line {
            return extend(&lines, caret_line, anchor, around, count);
        }
    }
    let failed = Failed {
        anchor: visual.map_or(cursor, |(_, anchor)| anchor),
        caret: cursor,
    };
    let mut start = caret_line;
    let white_in_front = lines.white(start);
    while start > 1 {
        let stop = match white_in_front {
            true => !lines.white(start - 1),
            false => lines.white(start - 1) || lines.starts_paragraph(start),
        };
        if stop {
            break;
        }
        start -= 1;
    }
    let mut end = start;
    while end <= last && lines.white(end) {
        end += 1;
    }
    end -= 1;
    let mut left = count - usize::from(!around && white_in_front);
    while left > 0 {
        left -= 1;
        if end == last {
            return Err(failed);
        }
        let to_white = !around && lines.white(end + 1);
        if around || !to_white {
            end += 1;
            while end < last && !lines.white(end + 1) && !lines.starts_paragraph(end + 1) {
                end += 1;
            }
        }
        if left == 0 && white_in_front && around {
            break;
        }
        if around || to_white {
            while end < last && lines.white(end + 1) {
                end += 1;
            }
        }
    }
    // With no blank lines after the paragraphs, `ap` takes the ones before them.
    if !white_in_front && !lines.white(end) && around {
        while start > 1 && lines.white(start - 1) {
            start -= 1;
        }
    }
    let anchor = match visual {
        // A linewise selection that does not grow from a single line grows by paragraphs instead.
        Some((VisualKind::Line, anchor)) if start == caret_line => {
            return extend(&lines, start, anchor, around, count);
        }
        Some((_, anchor)) if lines.number(anchor) == start => anchor,
        _ => lines.start(start),
    };
    Ok(Found {
        start: anchor,
        end: lines.start(end),
        inclusive: false,
        kind: Some(VisualKind::Line),
    })
}

/// Vim's `current_par` growing a Visual selection from `line` away from the `anchor`'s line by `count`
/// paragraphs, and by the blank lines after each when `around`. The caret moves even when it runs out of lines.
fn extend(
    lines: &Lines,
    mut line: usize,
    anchor: usize,
    around: bool,
    count: usize,
) -> Result<Found, Failed> {
    let forward = line >= lines.number(anchor);
    let edge = match forward {
        true => lines.last(),
        false => 1,
    };
    let step = |line: usize, toward: bool| match toward == forward {
        true => line + 1,
        false => line - 1,
    };
    let mut ran_out = false;
    for _ in 0..count {
        if line == edge {
            ran_out = true;
            break;
        }
        let mut was_white = None;
        for _ in 0..2 {
            line = step(line, true);
            let white = lines.white(line);
            if was_white == Some(white) {
                line = step(line, false);
                break;
            }
            while line != edge {
                let next = step(line, true);
                let starts = lines.starts_paragraph(match forward {
                    true => next,
                    false => line,
                });
                if white != lines.white(next) || (!white && starts) {
                    break;
                }
                line = next;
            }
            if !around || line == edge {
                break;
            }
            was_white = Some(white);
        }
    }
    let caret = lines.start(line);
    match ran_out {
        true => Err(Failed { anchor, caret }),
        false => Ok(Found {
            start: anchor,
            end: caret,
            inclusive: false,
            kind: None,
        }),
    }
}
