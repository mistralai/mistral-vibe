//! Vim Visual modes (`v` characterwise and `V` linewise) for the composer.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::count;
use super::edit::caret;
use super::find::{self, Find};
use super::motion::{self, right};
use super::object::{self, Object};
use super::operator::{change_lines, delete_lines};
use super::plan::Land;
use super::register::put_over;
use super::{insert, Mode, Pending, Plan, Vim};
use crate::app::{App, ChatInput};
use crate::chat_input::{clamp_offset, Action};
use crate::utils::graphemes::split_graphemes;
use crate::utils::input_edit::line_bounds;

/// Characterwise (`v`) or linewise (`V`) Visual selection.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum VisualKind {
    Char,
    Line,
}

/// The active Visual selection as a byte range, when the composer owns keys.
pub fn selection(app: &App) -> Option<(usize, usize)> {
    if !app.vim.enabled || !crate::input::composer_owns_key(app) {
        return None;
    }
    let Mode::Visual { kind, anchor } = app.vim.mode else {
        return None;
    };
    let (start, end) = span(&app.chat_input, kind, anchor, caret(app));
    (start < end).then_some((start, end))
}

/// Inclusive byte range covered by a Visual selection, widened to whole mentions; a characterwise end on a line break takes it.
pub(super) fn span(
    chat: &ChatInput,
    kind: VisualKind,
    anchor: usize,
    cursor: usize,
) -> (usize, usize) {
    let input = chat.input.as_str();
    let anchor = clamp_offset(input, anchor);
    let cursor = clamp_offset(input, cursor);
    let (lo, hi) = (anchor.min(cursor), anchor.max(cursor));
    let (start, end) = match kind {
        VisualKind::Char => (lo, right(input, hi)),
        VisualKind::Line => (line_bounds(input, lo).0, line_bounds(input, hi).1),
    };
    chat.mentions.widen(start, end)
}

fn toggle_kind(current: VisualKind, target: VisualKind, anchor: usize) -> Mode {
    if current == target {
        Mode::Normal
    } else {
        Mode::Visual {
            kind: target,
            anchor,
        }
    }
}

/// `r` in Visual mode: every selected character becomes `c`, line breaks stay.
fn replace_each(input: &str, (start, end): (usize, usize), c: char) -> Plan {
    let text = split_graphemes(&input[start..end])
        .map(|(_, grapheme)| match grapheme {
            "\n" => '\n',
            _ => c,
        })
        .collect();
    Plan::edit(start, end, text, Land::Start)
}

/// Handle one key in Visual mode.
pub(super) fn visual(
    vim: &mut Vim,
    kind: VisualKind,
    anchor: usize,
    chat: &ChatInput,
    key: KeyEvent,
) -> Plan {
    if key.code == KeyCode::Esc {
        // Esc cancels a command waiting for its character or object, as in Vim, and otherwise ends Visual mode.
        if !matches!(
            vim.pending.take(),
            Some(Pending::Char(_) | Pending::Find(..) | Pending::Object(..) | Pending::Operator(_))
        ) {
            vim.mode = Mode::Normal;
        }
        return Plan::default();
    }
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let plain = (key.modifiers - KeyModifiers::SHIFT).is_empty();
    if vim.pending.is_none() {
        (vim.count, vim.op_count) = (None, None);
    }
    match (vim.pending, key.code, plain) {
        (Some(Pending::Char('r')), _, _) => {
            vim.pending = None;
            // Any key that types no character is swallowed.
            let Some(c) = find::typed(key) else {
                return Plan::default();
            };
            vim.mode = Mode::Normal;
            return replace_each(input, span(chat, kind, anchor, cursor), c);
        }
        (Some(Pending::Find(_, cmd)), _, _) => {
            vim.pending = None;
            let count = count::take(vim);
            let Some(target) = find::typed(key) else {
                return Plan::default();
            };
            let find = Find::new(cmd, target);
            vim.find = Some(find);
            return find::motion(chat, find, count.unwrap_or(1), false);
        }
        (Some(Pending::Object(_, around)), KeyCode::Char(c), true) => {
            vim.pending = None;
            let count = count::take(vim);
            return match Object::named(c) {
                Some(object) => object::select(vim, around, object, chat, count),
                None => Plan::default(),
            };
        }
        (None | Some(Pending::Count), KeyCode::Char(c), true) if count::digit(vim, c) => {
            vim.pending = Some(Pending::Count);
            return Plan::default();
        }
        // An unsupported text object is swallowed.
        (Some(Pending::Char(_) | Pending::Object(..)), _, _) => {
            vim.pending = None;
            return Plan::default();
        }
        _ => {}
    }
    let c = match (key.code, plain) {
        (KeyCode::Char(c), true) => c,
        (KeyCode::Backspace, true) => 'h',
        (KeyCode::Delete, true) => 'd',
        (KeyCode::Char('h'), _) if key.modifiers == KeyModifiers::CONTROL => 'h',
        _ => {
            if vim.pending.take().is_some() || key.code == KeyCode::Enter {
                return Plan::default();
            }
            if key.modifiers == KeyModifiers::CONTROL && key.code == KeyCode::Char('r') {
                vim.mode = Mode::Normal;
                return Plan::restore(Action::Redo, 1);
            }
            // `Up` and `Down` (or `Ctrl+P` and `Ctrl+N`) stop at the draft's edges, like `k` and `j`.
            let key = crate::keymap::line_alias(key);
            let vertical =
                matches!(key.code, KeyCode::Up | KeyCode::Down) && key.modifiers.is_empty();
            return Plan {
                counted: vertical,
                ..Plan::keys(vec![key])
            };
        }
    };
    let count = count::take(vim);
    if let Some(Pending::Operator('g')) = vim.pending.take() {
        return motion::g(chat, c, count);
    }
    if let Some(plan) = motion::plan(vim, chat, c, count) {
        return plan;
    }
    // `Y`, `D`/`X` and `C`/`S`/`R` are `y`, `d` and `c` over the selection's whole lines, as in Vim.
    let (c, kind) = match c {
        'Y' => ('y', VisualKind::Line),
        'D' | 'X' => ('d', VisualKind::Line),
        'C' | 'S' | 'R' => ('c', VisualKind::Line),
        _ => (c, kind),
    };
    let (start, end) = span(chat, kind, anchor, cursor);
    let lines = kind == VisualKind::Line;
    // Linewise `d` and `y` leave a caret above the anchor's line in place, else at the selection's start.
    let top = match lines && cursor < line_bounds(input, anchor).0 {
        true => cursor,
        false => start,
    };
    match c {
        'v' => {
            vim.mode = toggle_kind(kind, VisualKind::Char, anchor);
            Plan::default()
        }
        'V' => {
            vim.mode = toggle_kind(kind, VisualKind::Line, anchor);
            Plan::default()
        }
        'o' | 'O' => {
            vim.mode = Mode::Visual {
                kind,
                anchor: cursor,
            };
            Plan::caret(clamp_offset(input, anchor))
        }
        'r' => {
            vim.pending = Some(Pending::Char(c));
            Plan::default()
        }
        'i' | 'a' => {
            vim.pending = Some(Pending::Object('v', c == 'a'));
            vim.op_count = count;
            Plan::default()
        }
        'd' | 'x' => {
            vim.mode = Mode::Normal;
            match lines {
                true => Plan {
                    undo_at: Some(top),
                    ..delete_lines(input, start, end)
                },
                false => Plan::delete(start, end),
            }
        }
        'c' | 's' if lines => change_lines(vim, input, start, start, end),
        'c' | 's' => insert(
            vim,
            Plan {
                caret: Some(start),
                ..Plan::delete(start, end)
            },
        ),
        'y' => {
            vim.mode = Mode::Normal;
            Plan {
                register: Some((start, end, lines)),
                copy: true,
                ..Plan::caret(top)
            }
        }
        'p' | 'P' => {
            vim.mode = Mode::Normal;
            put_over(chat, kind, (start, end), c == 'P', count.unwrap_or(1))
        }
        _ => Plan::default(),
    }
}
