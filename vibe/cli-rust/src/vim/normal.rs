//! Vim Normal-mode key handling.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::count;
use super::find::{self, Find};
use super::motion::{self, first_non_blank, left_on_line, right, right_on_line};
use super::object::{self, Object};
use super::operator::{char_command, found, lines, operator, vertical, Pending, BACKSPACE};
use super::plan::Land;
use super::register::put;
use super::{insert, Mode, Plan, Vim, VisualKind};
use crate::app::ChatInput;
use crate::chat_input::Action;
use crate::utils::input_edit::line_bounds;

/// Handle one key in Normal mode.
pub(super) fn normal(vim: &mut Vim, chat: &ChatInput, key: KeyEvent) -> Plan {
    let plain = (key.modifiers - KeyModifiers::SHIFT).is_empty();
    // A count lives only while its command is pending: whatever dropped the command dropped it too.
    if vim.pending.is_none() {
        (vim.count, vim.op_count) = (None, None);
    }
    if let Some(pending @ (Pending::Char(_) | Pending::Find(..))) = vim.pending {
        vim.pending = None;
        vim.repeat.record(key);
        let count = count::take(vim);
        vim.repeat.count(count);
        return literal(vim, chat, pending, key, count);
    }
    let counting = matches!(
        vim.pending,
        None | Some(Pending::Count | Pending::Operator('d' | 'c' | 'y'))
    );
    if let (KeyCode::Char(c), true) = (key.code, plain) {
        if counting && count::digit(vim, c) {
            vim.pending.get_or_insert(Pending::Count);
            return Plan::default();
        }
    }
    vim.repeat.record(key);
    let redo = key.modifiers == KeyModifiers::CONTROL && key.code == KeyCode::Char('r');
    // After an operator, Backspace crosses to the line above as in Vim; elsewhere it is `h`.
    let backspace = match vim.pending {
        Some(Pending::Operator('d' | 'c' | 'y')) => BACKSPACE,
        _ => 'h',
    };
    let c = match (key.code, plain) {
        (KeyCode::Char(c), true) => c,
        // Backspace (Ctrl+H on some terminals) moves left like `h` instead of deleting.
        (KeyCode::Backspace, true) => backspace,
        (KeyCode::Char('h'), _) if key.modifiers == KeyModifiers::CONTROL => backspace,
        _ if redo && matches!(vim.pending, None | Some(Pending::Count)) => {
            vim.pending = None;
            return Plan::restore(Action::Redo, count::take(vim).unwrap_or(1));
        }
        _ => {
            // Any other key cancels a pending command without forwarding it.
            if vim.pending.take().is_some() {
                return Plan::default();
            }
            return Plan::keys(vec![key]);
        }
    };
    let count = count::take(vim);
    vim.repeat.count(count);
    match vim.pending.take() {
        Some(Pending::Operator(op @ ('d' | 'c' | 'y'))) if matches!(c, 'i' | 'a') => {
            vim.pending = Some(Pending::Object(op, c == 'a'));
            vim.op_count = count;
            return Plan::default();
        }
        Some(Pending::Operator(op)) => return operator(vim, op, c, chat, count),
        // Anything but the second `g` of `dgg` cancels the operator without running.
        Some(Pending::Prefix(op)) => {
            return match c {
                'g' => vertical(vim, op, 'g', chat, count),
                _ => Plan::default(),
            }
        }
        Some(Pending::Object(op, around)) => {
            return match Object::named(c) {
                Some(object) => object::operate(vim, op, around, object, chat, count),
                None => Plan::default(),
            }
        }
        _ => {}
    }
    if let Some(plan) = motion::plan(vim, chat, c, count) {
        return plan;
    }
    command(vim, chat, key, c, count)
}

/// The character `key` types for the pending `r`, `f`, `F`, `t` or `T`; any other key cancels the command.
fn literal(
    vim: &mut Vim,
    chat: &ChatInput,
    pending: Pending,
    key: KeyEvent,
    count: Option<usize>,
) -> Plan {
    let Some(typed) = find::typed(key) else {
        return Plan::default();
    };
    match pending {
        Pending::Char(cmd) => char_command(cmd, typed, chat, count),
        Pending::Find(op, cmd) => {
            let find = Find::new(cmd, typed);
            vim.find = Some(find);
            let n = count.unwrap_or(1);
            match op {
                Some(op) => found(vim, op, chat, find, n, false),
                None => find::motion(chat, find, n, false),
            }
        }
        _ => Plan::default(),
    }
}

/// A Normal-mode command other than a motion, run `count` times where it takes one.
fn command(vim: &mut Vim, chat: &ChatInput, key: KeyEvent, c: char, count: Option<usize>) -> Plan {
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let n = count.unwrap_or(1);
    match c {
        'd' | 'c' | 'y' | 'r' => {
            vim.pending = Some(match c {
                'r' => Pending::Char(c),
                _ => Pending::Operator(c),
            });
            vim.op_count = count;
            Plan::default()
        }
        'v' | 'V' => {
            let kind = match c {
                'v' => VisualKind::Char,
                _ => VisualKind::Line,
            };
            vim.mode = Mode::Visual {
                kind,
                anchor: cursor,
            };
            Plan::default()
        }
        // `x` and `X` are `dl` and `dh`: with nothing to take, `.` still repeats them.
        'x' | 'X' => {
            vim.repeat.ran();
            match c {
                'x' => Plan::delete(cursor, right_on_line(input, cursor, n)),
                _ => Plan::delete(cursor, left_on_line(input, cursor, n)),
            }
        }
        's' => insert(vim, Plan::delete(cursor, right_on_line(input, cursor, n))),
        'S' => lines(vim, 'c', chat, n),
        'Y' => lines(vim, 'y', chat, n),
        'D' => operator(vim, 'd', '$', chat, count),
        'C' => operator(vim, 'c', '$', chat, count),
        'p' | 'P' => put(chat, c == 'p', n),
        'u' => Plan::restore(Action::Undo, n),
        'i' | 'a' | 'I' | 'A' | 'o' | 'O' => {
            // A count types the inserted text again when Insert mode ends.
            vim.repeat.times = n - 1;
            vim.repeat.open = matches!(c, 'o' | 'O');
            insert(vim, enter(c, input, cursor))
        }
        // An empty draft opens slash and shell modes, as in Insert mode.
        '/' | '!' if input.is_empty() => insert(vim, Plan::keys(vec![key])),
        _ => Plan::default(),
    }
}

/// Where `i`, `a`, `I`, `A`, `o` or `O` starts Insert mode; `o` and `O` open a line, which undo
/// removes leaving the caret where it was.
fn enter(c: char, input: &str, cursor: usize) -> Plan {
    let (start, end) = line_bounds(input, cursor);
    match c {
        'a' if cursor < end => Plan::caret(right(input, cursor)),
        'I' => Plan::caret(first_non_blank(input, cursor)),
        'A' => Plan::caret(end),
        'o' => Plan {
            undo_at: Some(cursor),
            ..Plan::insert(end, "\n".into(), Land::End)
        },
        'O' => Plan {
            undo_at: Some(cursor),
            ..Plan::insert(start, "\n".into(), Land::Start)
        },
        _ => Plan::default(),
    }
}
