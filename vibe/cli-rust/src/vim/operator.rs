//! The second key of a Normal-mode operator (`d`, `c`, `y`), prefix (`g`) or character command (`r`, `f`...).

mod lines;

use super::edit::past_mention;
use super::find::{self, Find};
use super::motion::{
    down, first_non_blank_caret, left, left_on_line, line_start, next_word_start, prev_word_start,
    repeat, right, right_on_line, word_end, word_end_here,
};
use super::plan::Land;
use super::{insert, Plan, Vim};
use crate::app::ChatInput;
use crate::utils::input_edit::line_bounds;
pub(super) use lines::{change_lines, delete_lines, lines, vertical, whole_lines};
use lines::{toward_indent, yank};

/// The motion Backspace stands for after `d`, `c` or `y`.
pub(super) const BACKSPACE: char = '\u{8}';

/// A Normal-mode command waiting for its next key.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Pending {
    /// A count, typed before its command.
    Count,
    /// Motion-taking operator (`d`, `c`, `y`) or the first `g` of `gg`.
    Operator(char),
    /// `g` after the operator (`d`, `c`, `y`) it moves for, waiting for the second `g` of `gg`.
    Prefix(char),
    /// Literal-character command (`r`).
    Char(char),
    /// `f`, `F`, `t` or `T` waiting for the character it finds, after the operator (`d`, `c`, `y`) it moves for.
    Find(Option<char>, char),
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
        ('c' | 'd' | 'y', 'j' | 'k' | 'G') => return vertical(vim, op, motion, chat, count),
        ('c' | 'd' | 'y', 'g') => {
            vim.pending = Some(Pending::Prefix(op));
            vim.op_count = count;
            return Plan::default();
        }
        ('c' | 'd' | 'y', 'f' | 'F' | 't' | 'T') => {
            vim.pending = Some(Pending::Find(Some(op), motion));
            vim.op_count = count;
            return Plan::default();
        }
        ('c' | 'd' | 'y', ';' | ',') => {
            return match vim.find {
                Some(last) => found(vim, op, chat, last.again(motion == ','), n, true),
                None => Plan::default(),
            }
        }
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
    let starts_line = |at: usize| line_bounds(input, at).0 == at;
    match span(op, motion, chat, n) {
        // From a line start, `d`/`c` Backspace across lines still taking characters registers whole lines, as in Vim.
        Some((from, to, false))
            if motion == BACKSPACE && from < to && starts_line(from) && starts_line(to) =>
        {
            let plan = range(vim, op, from, to, false, input);
            match plan.register {
                Some((from, to, false)) => Plan {
                    register: Some((from, to - 1, true)),
                    ..plan
                },
                _ => plan,
            }
        }
        Some((from, to, exclusive)) => range(vim, op, from, to, exclusive, input),
        None => Plan::default(),
    }
}

/// `op` over what `find` moves across `n` times: through its target forward, up to the caret backward. A find
/// that fails cancels the operator.
pub(super) fn found(
    vim: &mut Vim,
    op: char,
    chat: &ChatInput,
    find: Find,
    n: usize,
    again: bool,
) -> Plan {
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let Some(at) = find::target(input, cursor, find, n, again) else {
        return Plan::default();
    };
    let (from, to) = match find.forward {
        true => (cursor, right(input, at)),
        false => (at, cursor),
    };
    let (from, to) = chat.mentions.widen(from, to);
    range(vim, op, from, to, !find.forward, input)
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
            change_lines(vim, input, from, start, end)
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
        // A delete that takes nothing still moves the caret to where it starts.
        _ if from == to => Plan::caret(from),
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
        // `l` may take the line's last character; with nothing to take, the operator still runs, as in Vim.
        'l' => (cursor, right_on_line(input, cursor, n), true),
        'h' => (left_on_line(input, cursor, n), cursor, true),
        BACKSPACE => back_across_lines(op, input, cursor, n),
        _ => return None,
    })
}

/// `n` Backspaces back from `cursor`: across a line start `d`/`c` take the break, `y` lands on the char before.
fn back_across_lines(op: char, input: &str, cursor: usize, n: usize) -> (usize, usize, bool) {
    let (mut at, mut crossed) = (cursor, false);
    for _ in 0..n {
        if at == 0 {
            break;
        }
        let prev = left(input, at);
        // Vim treats only a break after a non-empty line as one to join.
        let joins = input[prev..].starts_with('\n') && prev > 0 && !input[..prev].ends_with('\n');
        crossed |= joins;
        at = match joins && op == 'y' {
            true => left(input, prev),
            false => prev,
        };
    }
    (at, cursor, !(crossed && op != 'y'))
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
