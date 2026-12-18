//! The second key of a Normal-mode operator (`d`, `c`, `y`), prefix (`g`) or character command (`r`).

use super::edit::past_mention;
use super::motion::{
    down, first_non_blank, first_non_blank_caret, line_start, next_word_start, prev_word_start,
    repeat, right, word_end, word_end_here,
};
use super::plan::Land;
use super::{insert, Plan, Vim};
use crate::app::ChatInput;
use crate::utils::input_edit::line_bounds;

/// A Normal-mode command waiting for its next key.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Pending {
    /// A count, typed before its command.
    Count,
    /// Motion-taking operator (`d`, `c`, `y`) or prefix (`g`).
    Operator(char),
    /// Literal-character command (`r`, and future `f`/`F`/`t`/`T`).
    Char(char),
    /// Text object prefix `i` (false) or `a` (true) after `d`, `c`, `y`, or in Visual mode (`v`).
    Object(char, bool),
}

/// A Normal-mode command waiting for a literal character: `r` replaces `count` characters, or fails without them.
pub(super) fn char_command(cmd: char, c: char, chat: &ChatInput, count: Option<usize>) -> Plan {
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let end = line_bounds(input, cursor).1;
    let n = count.unwrap_or(1);
    let mut to = cursor;
    for _ in 0..n {
        if cmd != 'r' || to >= end {
            return Plan::default();
        }
        to = right(input, to);
    }
    Plan::edit(cursor, to, c.to_string().repeat(n), Land::Last)
}

/// The second key of `d`, `c`, `y` or `g`, moved `count` times; anything unbound cancels the operator, and so does a motion that fails.
pub(super) fn operator(
    vim: &mut Vim,
    op: char,
    motion: char,
    chat: &ChatInput,
    count: Option<usize>,
) -> Plan {
    let input = chat.input.as_str();
    let n = count.unwrap_or(1);
    match (op, motion) {
        ('g', 'g') => return Plan::caret(first_non_blank_caret(input, line_start(input, n))),
        ('d', 'd') | ('c', 'c') | ('y', 'y') => return lines(vim, op, chat, n),
        ('c' | 'd' | 'y', _) => {}
        _ => return Plan::default(),
    }
    // `b` fails from the text start, which a counted `b` reaches early only by stopping on an empty first
    // line; the caret stays there.
    let stuck = match input.is_empty() || input.starts_with('\n') {
        true => repeat(n - 1, chat.cursor, |at| prev_word_start(input, at)),
        false => chat.cursor,
    };
    if motion == 'b' && stuck == 0 {
        return Plan::caret(0);
    }
    match span(op, motion, chat, n) {
        Some((from, to, exclusive)) => range(vim, op, from, to, exclusive, input),
        None => Plan::default(),
    }
}

/// `dd`, `cc` or `yy` over `n` lines from the caret's; it fails from the last line when `n > 1`.
pub(super) fn lines(vim: &mut Vim, op: char, chat: &ChatInput, n: usize) -> Plan {
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let Some(last) = down(input, cursor, n - 1) else {
        return Plan::default();
    };
    let (start, end) = (line_bounds(input, cursor).0, line_bounds(input, last).1);
    if op != 'y' {
        vim.repeat.ran();
    }
    match op {
        'd' => toward_indent(input, cursor, delete_lines(input, start, end)),
        'c' => toward_indent(input, cursor, change_lines(vim, start, end)),
        _ => yank(start, end, true, None),
    }
}

/// Copy `from..to` to the register and the clipboard, moving the caret to `caret`.
fn yank(from: usize, to: usize, lines: bool, caret: Option<usize>) -> Plan {
    Plan {
        register: Some((from, to, lines)),
        copy: true,
        caret,
        ..Plan::default()
    }
}

/// `op` (`d`, `c` or `y`) over `from..to`, after Vim's exclusive and linewise adjustments.
pub(super) fn range(
    vim: &mut Vim,
    op: char,
    from: usize,
    to: usize,
    exclusive: bool,
    input: &str,
) -> Plan {
    let (from, to, lines) = adjust(input, op, from, to, exclusive);
    if op != 'y' {
        vim.repeat.ran();
    }
    // After `adjust` a span never ends at the start of a later line, so `to` is on its last line.
    let line_span = || (line_bounds(input, from).0, line_bounds(input, to).1);
    match (op, lines) {
        ('y', true) => {
            let (start, end) = line_span();
            yank(start, end, true, Some(from))
        }
        // A yank leaves the caret at the start of what it took.
        ('y', false) => yank(from, to, false, Some(from)),
        ('d', true) => {
            let (start, end) = line_span();
            toward_indent(input, from, delete_lines(input, start, end))
        }
        (_, true) => {
            let (start, end) = line_span();
            change_lines(vim, start, end)
        }
        // An inclusive change on an empty line still empties the register.
        ('c', false) => insert(
            vim,
            Plan {
                caret: Some(from),
                register: (from != to || !exclusive).then_some((from, to, false)),
                ..Plan::delete(from, to)
            },
        ),
        _ => Plan::delete(from, to),
    }
}

/// The byte range `op` takes with `motion` moved `n` times, and whether the motion is exclusive; `None` when unbound or failing.
fn span(op: char, motion: char, chat: &ChatInput, n: usize) -> Option<(usize, usize, bool)> {
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let start = line_bounds(input, cursor).0;
    let word = |at: usize, end: usize| past_mention(chat, 'w', next_word_start(input, at).min(end));
    Some(match motion {
        // `cw` on a word changes to the end of its `n`th word, like `ce`; on a blank it acts like `dw`.
        'w' => match word_end_here(input, cursor).filter(|_| op == 'c') {
            Some(last) => {
                let last = repeat(n - 1, last, |at| word_end(input, at));
                (cursor, right(input, last), false)
            }
            None => {
                // The last word stops at its line's end; from an empty line it takes the line break.
                let at = repeat(n - 1, cursor, |at| word(at, input.len()));
                match line_bounds(input, at) {
                    (start, end) if start == end && end < input.len() => (cursor, end + 1, true),
                    (_, end) => (cursor, word(at, end).min(end), true),
                }
            }
        },
        'e' => {
            let last = repeat(n, cursor, |at| word_end(input, at));
            (cursor, right(input, last), false)
        }
        'b' => (
            repeat(n, cursor, |at| prev_word_start(input, at)),
            cursor,
            true,
        ),
        '0' => (start, cursor, true),
        '^' => {
            let to = first_non_blank_caret(input, cursor);
            (cursor.min(to), cursor.max(to), true)
        }
        '$' => (
            cursor,
            line_bounds(input, down(input, cursor, n - 1)?).1,
            false,
        ),
        _ => return None,
    })
}

/// Vim's operator rules: an exclusive span ending at a line start ends on the line before, and takes
/// whole lines when it starts in its line's indent; `d` across lines takes whole lines when only blanks
/// surround it.
fn adjust(input: &str, op: char, from: usize, to: usize, exclusive: bool) -> (usize, usize, bool) {
    let in_indent = input[line_bounds(input, from).0..from]
        .chars()
        .all(char::is_whitespace);
    let spans_lines = |to: usize| input[from..to].contains('\n');
    let mut to = to;
    if exclusive && spans_lines(to) && line_bounds(input, to).0 == to {
        to -= 1;
        if in_indent {
            return (from, to, true);
        }
    }
    let blank_after = input[to..line_bounds(input, to).1]
        .chars()
        .all(char::is_whitespace);
    (
        from,
        to,
        op == 'd' && spans_lines(to) && blank_after && in_indent,
    )
}

/// `plan` with undo and redo leaving the caret at `cursor`, or on its line's first non-blank when past it.
pub(super) fn toward_indent(input: &str, cursor: usize, plan: Plan) -> Plan {
    Plan {
        undo_at: Some(first_non_blank(input, cursor).min(cursor)),
        ..plan
    }
}

/// Delete whole lines `start..end` and one newline into the register, leaving the caret on the remaining line's first non-blank; an empty draft has none.
pub(super) fn delete_lines(input: &str, start: usize, end: usize) -> Plan {
    if input.is_empty() {
        return Plan::default();
    }
    let (from, to, after) = match end < input.len() {
        true => (
            start,
            end + 1,
            first_non_blank(input, end + 1) - (end + 1 - start),
        ),
        false if start > 0 => (start - 1, end, first_non_blank(input, start - 1)),
        false => (start, end, start),
    };
    Plan {
        register: Some((start, end, true)),
        undo_at: Some(start),
        after: Some(after),
        ..Plan::delete(from, to)
    }
}

/// Empty whole lines `start..end` into the register and insert where they were.
pub(super) fn change_lines(vim: &mut Vim, start: usize, end: usize) -> Plan {
    insert(
        vim,
        Plan {
            caret: Some(start),
            register: Some((start, end, true)),
            ..Plan::delete(start, end)
        },
    )
}
