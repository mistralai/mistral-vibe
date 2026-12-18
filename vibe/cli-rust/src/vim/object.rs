//! Word text objects (`iw`, `aw`, `iW`, `aW`) after `d` or `c`, and in Visual mode, ported from Vim's
//! `current_word`.

mod walk;

use super::motion::right;
use super::operator::range;
use super::{Mode, Plan, Vim, VisualKind};
use crate::app::ChatInput;
use walk::{Step, Walk};

/// Vim's `current_word`: the object's start, its last position and whether that is inclusive. From a
/// single character it takes `count` objects; a wider Visual selection (`anchor`) grows by `count`.
/// `Err` holds the start and where the caret was left when the object fails; Visual mode keeps both.
fn current_word(
    input: &str,
    cursor: usize,
    anchor: Option<usize>,
    (around, big): (bool, bool),
    count: usize,
) -> Result<(usize, usize, bool), (usize, usize)> {
    let mut walk = Walk {
        input,
        at: cursor,
        big,
    };
    let mut start = anchor.unwrap_or(cursor);
    let mut inclusive = true;
    let mut include_white = false;
    let mut count = count.max(1);
    if anchor.is_none_or(|anchor| anchor == cursor) {
        walk.back_in_line();
        start = walk.at;
        if (walk.cls() == 0) == around {
            // Failing before the first object is in leaves a Visual anchor where it was.
            if !walk.end_word() {
                return Err((anchor.unwrap_or(cursor), walk.at));
            }
        } else {
            walk.fwd_word();
            match walk.col0() {
                true => _ = walk.decl(),
                false => _ = walk.oneleft(),
            }
            include_white = around;
        }
        count -= 1;
    }
    while count > 0 {
        inclusive = true;
        let ok = match anchor.is_some() && walk.at < start {
            // A Visual selection whose caret is before its anchor grows backward.
            true => {
                walk.decl() != Step::Fail
                    && match around != (walk.cls() != 0) {
                        true => walk.bck_word(),
                        false => {
                            walk.bckend_word() && {
                                walk.incl();
                                true
                            }
                        }
                    }
            }
            false => {
                walk.incl() != Step::Fail
                    && match around != (walk.cls() == 0) {
                        true if !walk.fwd_word() && count > 1 => false,
                        true => {
                            inclusive = walk.oneleft();
                            true
                        }
                        false => walk.end_word(),
                    }
            }
        };
        if !ok {
            return Err((start, walk.at));
        }
        count -= 1;
    }
    if include_white && (walk.cls() != 0 || (walk.col0() && !inclusive)) {
        // With no blanks after the words, `aw` takes the blanks before them, unless they are the indent.
        let mut before = Walk { at: start, ..walk };
        if before.oneleft() {
            before.back_in_line();
            if before.cls() == 0 && !before.col0() {
                start = before.at;
            }
        }
    }
    Ok((start, walk.at, inclusive))
}

/// `d`, `c` or `y` with `count` word objects: `around` for `a`, `big` for `W`.
pub(super) fn operate(
    vim: &mut Vim,
    op: char,
    around: bool,
    big: bool,
    chat: &ChatInput,
    count: Option<usize>,
) -> Plan {
    let input = chat.input.as_str();
    let n = count.unwrap_or(1);
    match current_word(input, chat.cursor, None, (around, big), n) {
        // The end can fall before the start, from an empty last line; Vim then swaps them.
        Ok((start, end, inclusive)) => {
            let (from, last) = (start.min(end), start.max(end));
            // An inclusive end on a line end takes nothing there: only a span across lines joins them.
            let to = match inclusive && !input[last..].starts_with('\n') {
                true => right(input, last),
                false => last,
            };
            let (from, to) = chat.mentions.widen(from, to);
            range(vim, op, from, to, !inclusive, input)
        }
        Err((_, at)) => Plan::caret(at),
    }
}

/// A word object in Visual mode: selects it from a single character, else grows the selection; a linewise
/// selection becomes characterwise.
pub(super) fn select(
    vim: &mut Vim,
    anchor: usize,
    around: bool,
    big: bool,
    chat: &ChatInput,
    count: Option<usize>,
) -> Plan {
    let (cursor, n) = (chat.cursor, count.unwrap_or(1));
    match current_word(&chat.input, cursor, Some(anchor), (around, big), n) {
        Ok((anchor, at, _)) => {
            vim.mode = Mode::Visual {
                kind: VisualKind::Char,
                anchor,
            };
            Plan::caret(at)
        }
        // A failing object still moved the anchor, as Vim does, but keeps the selection's kind.
        Err((start, at)) => {
            if let Mode::Visual { anchor, .. } = &mut vim.mode {
                *anchor = start;
            }
            Plan::caret(at)
        }
    }
}
