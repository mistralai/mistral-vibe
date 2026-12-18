//! `f`, `F`, `t` and `T` find a character on the caret's line, and `;` and `,` repeat the last find, ported
//! from Vim's `searchc`.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::motion::{left, right};
use super::Plan;
use crate::app::ChatInput;
use crate::utils::input_edit::line_bounds;

/// A character find, which `;` and `,` repeat.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Find {
    /// Toward the line's end (`f`, `t`).
    pub forward: bool,
    /// Stops next to the character instead of on it (`t`, `T`).
    pub till: bool,
    pub target: char,
}

impl Find {
    /// The find `cmd` (`f`, `F`, `t` or `T`) of `target`.
    pub(super) fn new(cmd: char, target: char) -> Self {
        Self {
            forward: matches!(cmd, 'f' | 't'),
            till: matches!(cmd, 't' | 'T'),
            target,
        }
    }

    /// `;` repeats the find as it was typed, `,` in the other direction.
    pub(super) fn again(self, reverse: bool) -> Self {
        Self {
            forward: self.forward != reverse,
            ..self
        }
    }
}

/// The character `key` types as a find's target; any other key cancels the find.
pub(super) fn typed(key: KeyEvent) -> Option<char> {
    match key.code {
        KeyCode::Char(c) if (key.modifiers - KeyModifiers::SHIFT).is_empty() => Some(c),
        KeyCode::Tab if key.modifiers.is_empty() => Some('\t'),
        _ => None,
    }
}

/// Where `find` lands `n` times over from `cursor`, or `None` when the line holds too few matches. A `;` or `,`
/// (`again`) of a single `t` or `T` moves even from right next to its character, as Vim's does without the `;`
/// flag in `'cpoptions'`.
pub(super) fn target(
    input: &str,
    cursor: usize,
    find: Find,
    n: usize,
    again: bool,
) -> Option<usize> {
    let (start, end) = line_bounds(input, cursor);
    let mut at = cursor;
    let mut stop = !(again && find.till && n == 1);
    for _ in 0..n {
        loop {
            if find.forward {
                at = right(input, at);
                if at >= end {
                    return None;
                }
            } else {
                if at <= start {
                    return None;
                }
                at = left(input, at);
            }
            if stop && input[at..].starts_with(find.target) {
                break;
            }
            stop = true;
        }
    }
    Some(match (find.till, find.forward) {
        (false, _) => at,
        (true, true) => left(input, at),
        (true, false) => right(input, at),
    })
}

/// The caret moved by `find` `n` times; a find that fails leaves it.
pub(super) fn motion(chat: &ChatInput, find: Find, n: usize, again: bool) -> Plan {
    match target(&chat.input, chat.cursor, find, n, again) {
        Some(at) => Plan::caret(at),
        None => Plan::default(),
    }
}
