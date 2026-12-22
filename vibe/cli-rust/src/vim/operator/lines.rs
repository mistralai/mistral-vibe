//! Operators over whole lines: `dd`, `cc`, `yy`, linewise text objects, and the deletes and changes they plan.

use crate::app::ChatInput;
use crate::chat_input::clamp_offset;
use crate::utils::input_edit::line_bounds;
use crate::vim::motion::{
    aimed_column, down, first_non_blank, first_non_blank_caret, last_char, line_start, same_column,
    up,
};
use crate::vim::{insert, Plan, Vim};

/// `dd`, `cc` or `yy` over `n` lines from the caret's; it fails from the last line when `n > 1`.
pub(in crate::vim) fn lines(vim: &mut Vim, op: char, chat: &ChatInput, n: usize) -> Plan {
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
        'c' => change_lines(vim, input, cursor, start, end),
        // The caret stays, but `j` and `k` aim at its column again, as in Vim.
        _ => yank(start, end, true, Some(cursor)),
    }
}

/// `op` over the whole lines from the caret's to where `j`, `k`, `G` or `gg` (`g`) moves it `count` times; a
/// motion that fails cancels the operator. A yank, and undo after a delete, leave the caret where the lines start
/// being taken: the caret, or the motion's target when it comes first. `j` and `k` aim at the kept column, as
/// they do alone, and `G` and `gg` land on their line's first non-blank.
pub(in crate::vim) fn vertical(
    vim: &mut Vim,
    op: char,
    motion: char,
    chat: &ChatInput,
    count: Option<usize>,
) -> Plan {
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let n = count.unwrap_or(1);
    let column = |line: usize| {
        let at = same_column(input, aimed_column(chat), line);
        chat.mentions.around(at).map_or(at, |(start, _)| start)
    };
    let indent = |line: usize| first_non_blank_caret(input, line);
    let target = match motion {
        'j' => down(input, cursor, n).map(column),
        'k' => up(input, cursor, n).map(column),
        'G' => Some(indent(count.map_or(input.len(), |n| line_start(input, n)))),
        'g' => Some(indent(line_start(input, n))),
        _ => None,
    };
    let Some(target) = target else {
        return Plan::default();
    };
    let (from, to) = (cursor.min(target), cursor.max(target));
    let plan = whole_lines(vim, op, input, from, to);
    match op {
        'd' => Plan {
            undo_at: Some(from),
            ..plan
        },
        _ => plan,
    }
}

/// `op` over the whole lines from `from`'s to `to`'s, as a linewise text object takes them: a yank moves the
/// caret to `from`, and undo puts it back at the first line's start.
pub(in crate::vim) fn whole_lines(
    vim: &mut Vim,
    op: char,
    input: &str,
    from: usize,
    to: usize,
) -> Plan {
    let (start, end) = (line_bounds(input, from).0, line_bounds(input, to).1);
    if op != 'y' {
        vim.repeat.ran();
    }
    match op {
        'd' => delete_lines(input, start, end),
        'c' => change_lines(vim, input, from, start, end),
        _ => yank(start, end, true, Some(from)),
    }
}

/// Copy `from..to` to the register and the clipboard, moving the caret to `caret`.
pub(super) fn yank(from: usize, to: usize, lines: bool, caret: Option<usize>) -> Plan {
    Plan {
        register: Some((from, to, lines)),
        copy: true,
        caret,
        ..Plan::default()
    }
}

/// `plan` with undo and redo leaving the caret at `cursor`, or on its line's first non-blank when past it.
pub(super) fn toward_indent(input: &str, cursor: usize, plan: Plan) -> Plan {
    Plan {
        undo_at: Some(first_non_blank(input, cursor).min(cursor)),
        ..plan
    }
}

/// Delete whole lines `start..end` and one newline into the register, leaving the caret on the remaining line's first non-blank; an empty draft has none.
pub(in crate::vim) fn delete_lines(input: &str, start: usize, end: usize) -> Plan {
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

/// Empty whole lines `start..end` into the register and insert where they were. Undo puts the caret back where
/// Vim's does for a change begun at `from`: toward the indent of `from`'s line, or, when several lines change, on
/// the second one at `from`'s column, as Vim deletes the lines after the first one first.
pub(in crate::vim) fn change_lines(
    vim: &mut Vim,
    input: &str,
    from: usize,
    start: usize,
    end: usize,
) -> Plan {
    let plan = insert(
        vim,
        Plan {
            caret: Some(start),
            register: Some((start, end, true)),
            ..Plan::delete(start, end)
        },
    );
    let Some(first_break) = input[start..end].find('\n') else {
        return toward_indent(input, from, plan);
    };
    let second = start + first_break + 1;
    let column = from - line_bounds(input, from).0;
    Plan {
        undo_at: Some(clamp_offset(input, second + column).min(last_char(input, second))),
        ..plan
    }
}
