//! Text objects after `d`, `c` or `y`, and in Visual mode: words (`iw`, `aw`, `iW`, `aW`), ported from Vim's
//! `current_word`, and brackets, quotes and paragraphs.

mod block;
mod paragraph;
mod quote;
mod walk;

use super::motion::right;
use super::operator::{range, whole_lines};
use super::{Mode, Plan, Vim, VisualKind};
use crate::app::ChatInput;
use walk::{Step, Walk};

/// A text object, named by the key after `i` or `a`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Object {
    Word {
        big: bool,
    },
    /// The text between an opening and a closing bracket.
    Block(char, char),
    Quote(char),
    Paragraph,
}

impl Object {
    /// The object `c` names after `i` or `a`, as in Vim's `nv_object`.
    pub(super) fn named(c: char) -> Option<Self> {
        Some(match c {
            'w' | 'W' => Self::Word { big: c == 'W' },
            '(' | ')' | 'b' => Self::Block('(', ')'),
            '{' | '}' | 'B' => Self::Block('{', '}'),
            '[' | ']' => Self::Block('[', ']'),
            '<' | '>' => Self::Block('<', '>'),
            '"' | '\'' | '`' => Self::Quote(c),
            'p' => Self::Paragraph,
            _ => return None,
        })
    }
}

/// What an object covers: its start (an operator's start, or the new Visual anchor), where the caret goes,
/// whether an operator takes the caret's character, and the Visual kind it sets (`None` keeps the selection's;
/// `Line` makes an operator take whole lines).
pub(super) struct Found {
    pub(super) start: usize,
    pub(super) end: usize,
    pub(super) inclusive: bool,
    pub(super) kind: Option<VisualKind>,
}

/// Where a failing object leaves the Visual anchor and the caret.
#[derive(Clone, Copy)]
pub(super) struct Failed {
    pub(super) anchor: usize,
    pub(super) caret: usize,
}

/// What `count` `object`s cover from the caret, with their surroundings when `around`. In Visual mode `visual`
/// holds the selection's kind and anchor, and the object grows the selection.
fn locate(
    object: Object,
    input: &str,
    cursor: usize,
    visual: Option<(VisualKind, usize)>,
    around: bool,
    count: usize,
) -> Result<Found, Failed> {
    let anchor = visual.map(|(_, anchor)| anchor);
    match object {
        Object::Word { big } => current_word(input, cursor, anchor, (around, big), count)
            .map(|(start, end, inclusive)| Found {
                start,
                end,
                inclusive,
                kind: Some(VisualKind::Char),
            })
            .map_err(|(anchor, caret)| Failed { anchor, caret }),
        Object::Block(open, close) => {
            block::current(input, cursor, anchor, around, (open, close), count)
        }
        Object::Quote(quote) => quote::current(input, cursor, anchor, around, quote, count),
        Object::Paragraph => paragraph::current(input, cursor, visual, around, count),
    }
}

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

/// `d`, `c` or `y` with `count` `object`s, with their surroundings when `around`.
pub(super) fn operate(
    vim: &mut Vim,
    op: char,
    around: bool,
    object: Object,
    chat: &ChatInput,
    count: Option<usize>,
) -> Plan {
    let input = chat.input.as_str();
    let n = count.unwrap_or(1);
    match locate(object, input, chat.cursor, None, around, n) {
        Ok(Found {
            start,
            end,
            kind: Some(VisualKind::Line),
            ..
        }) => whole_lines(vim, op, input, start, end),
        // The end can fall before the start, from an empty last line; Vim then swaps them.
        Ok(Found {
            start,
            end,
            inclusive,
            ..
        }) => {
            let (from, last) = (start.min(end), start.max(end));
            // An inclusive end on a line end takes nothing there: only a span across lines joins them.
            let to = match inclusive && !input[last..].starts_with('\n') {
                true => right(input, last),
                false => last,
            };
            let (from, to) = chat.mentions.widen(from, to);
            range(vim, op, from, to, !inclusive, input)
        }
        Err(Failed { caret, .. }) => Plan::caret(caret),
    }
}

/// `count` `object`s in Visual mode: selects them from a single character, else grows the selection, and sets
/// the selection's kind as Vim does.
pub(super) fn select(
    vim: &mut Vim,
    around: bool,
    object: Object,
    chat: &ChatInput,
    count: Option<usize>,
) -> Plan {
    let Mode::Visual { kind, anchor } = vim.mode else {
        return Plan::default();
    };
    let visual = Some((kind, anchor));
    match locate(
        object,
        &chat.input,
        chat.cursor,
        visual,
        around,
        count.unwrap_or(1),
    ) {
        Ok(found) => {
            vim.mode = Mode::Visual {
                kind: found.kind.unwrap_or(kind),
                anchor: found.start,
            };
            Plan::caret(found.end)
        }
        // A failing object may still move the anchor and the caret, as Vim does, but keeps the selection's kind.
        Err(failed) => {
            vim.mode = Mode::Visual {
                kind,
                anchor: failed.anchor,
            };
            Plan::caret(failed.caret)
        }
    }
}
