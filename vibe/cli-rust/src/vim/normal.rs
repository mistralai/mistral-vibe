//! Vim Normal-mode key handling.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::motion::{self, first_non_blank, left, right};
use super::operator::{char_command, operator, Pending};
use super::{insert, Plan, Vim};
use crate::app::ChatInput;
use crate::chat_input::Action;
use crate::utils::input_edit::line_bounds;

fn press(code: KeyCode, modifiers: KeyModifiers) -> KeyEvent {
    KeyEvent::new(code, modifiers)
}

fn newline() -> KeyEvent {
    press(KeyCode::Char('j'), KeyModifiers::CONTROL)
}

/// Handle one key in Normal mode.
pub(super) fn normal(vim: &mut Vim, chat: &ChatInput, key: KeyEvent) -> Plan {
    let plain = (key.modifiers - KeyModifiers::SHIFT).is_empty();
    if let Some(Pending::Char(cmd)) = vim.pending {
        vim.pending = None;
        return match (key.code, plain) {
            (KeyCode::Char(c), true) => char_command(cmd, c, chat),
            _ => Plan::default(),
        };
    }
    let c = match (key.code, plain) {
        (KeyCode::Char(c), true) => c,
        // Backspace (Ctrl+H on some terminals) moves left like `h` instead of deleting.
        (KeyCode::Backspace, true) => 'h',
        (KeyCode::Char('h'), _) if key.modifiers == KeyModifiers::CONTROL => 'h',
        _ => {
            // Any non-motion key cancels a pending operator without forwarding it.
            if vim.pending.take().is_some() {
                return Plan::default();
            }
            if key.modifiers == KeyModifiers::CONTROL && key.code == KeyCode::Char('r') {
                return Plan::restore(Action::Redo);
            }
            return Plan::keys(vec![key]);
        }
    };
    if let Some(Pending::Operator(op)) = vim.pending.take() {
        return operator(vim, op, c, chat);
    }
    if let Some(plan) = motion::plan(vim, chat, c) {
        return plan;
    }
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let (start, end) = line_bounds(input, cursor);
    match c {
        'd' | 'c' => {
            vim.pending = Some(Pending::Operator(c));
            Plan::default()
        }
        'r' => {
            vim.pending = Some(Pending::Char(c));
            Plan::default()
        }
        'x' if cursor < end => Plan::delete(cursor, right(input, cursor)),
        'X' if cursor > start => Plan::delete(cursor, left(input, cursor)),
        's' if cursor < end => insert(vim, Plan::delete(cursor, right(input, cursor))),
        's' => insert(vim, Plan::default()),
        'S' => insert(
            vim,
            Plan {
                caret: Some(start),
                ..Plan::delete(start, end)
            },
        ),
        'D' => Plan::delete(cursor, end),
        'C' => insert(vim, Plan::delete(cursor, end)),
        'u' => Plan::restore(Action::Undo),
        'i' => insert(vim, Plan::default()),
        'a' if cursor < end => insert(vim, Plan::caret(right(input, cursor))),
        'a' => insert(vim, Plan::default()),
        'I' => insert(vim, Plan::caret(first_non_blank(input, cursor))),
        'A' => insert(vim, Plan::caret(end)),
        'o' => insert(
            vim,
            Plan {
                caret: Some(end),
                keys: vec![newline()],
                ..Plan::default()
            },
        ),
        'O' => insert(
            vim,
            Plan {
                caret: Some(start),
                keys: vec![newline(), press(KeyCode::Left, KeyModifiers::NONE)],
                ..Plan::default()
            },
        ),
        // An empty draft opens slash and shell modes, as in Insert mode.
        '/' | '!' if input.is_empty() => insert(vim, Plan::keys(vec![key])),
        _ => Plan::default(),
    }
}
