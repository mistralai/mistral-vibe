//! Vim motion targets, as byte offsets into the composer text.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use unicode_width::UnicodeWidthChar;

use super::edit::past_mention;
use super::find;
use super::operator::Pending;
use super::{Mode, Plan, Vim};
use crate::app::ChatInput;
use crate::ui::tab_cells::{cells, cells_width};
use crate::utils::graphemes::split_graphemes;
use crate::utils::input_edit::{cursor_left, cursor_right, is_word, line_bounds};

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Class {
    Blank,
    Word,
    Punct,
    EmptyLine,
}

/// The graphemes of `input[from..to]` with their offset and class; an empty line is a word of its own.
pub(super) fn units(
    input: &str,
    from: usize,
    to: usize,
) -> impl Iterator<Item = (usize, Class)> + '_ {
    split_graphemes(&input[from..to]).map(move |(i, grapheme)| {
        let at = from + i;
        let base = grapheme.chars().find(|c| c.width() != Some(0));
        let class = match base.unwrap_or(' ') {
            '\n' if at == 0 || input[..at].ends_with('\n') => Class::EmptyLine,
            c if c.is_whitespace() => Class::Blank,
            c if is_word(c) => Class::Word,
            _ => Class::Punct,
        };
        (at, class)
    })
}

/// The grapheme start before `cursor`.
pub fn left(input: &str, mut cursor: usize) -> usize {
    cursor_left(input, &mut cursor);
    cursor
}

/// The grapheme end after `cursor`.
pub fn right(input: &str, mut cursor: usize) -> usize {
    cursor_right(input, &mut cursor);
    cursor
}

/// `w`: the start of the next word, crossing lines; the text end when there is none.
pub fn next_word_start(input: &str, cursor: usize) -> usize {
    let mut rest = units(input, cursor, input.len()).peekable();
    if let Some((_, first)) = rest.next_if(|&(_, class)| class != Class::Blank) {
        if first != Class::EmptyLine {
            while rest.next_if(|&(_, class)| class == first).is_some() {}
        }
    }
    rest.find(|&(_, class)| class != Class::Blank)
        .map_or(input.len(), |(i, _)| i)
}

/// `b`: the start of the word before the caret.
pub fn prev_word_start(input: &str, cursor: usize) -> usize {
    let before: Vec<_> = units(input, 0, cursor).collect();
    let mut words = before
        .into_iter()
        .rev()
        .skip_while(|&(_, class)| class == Class::Blank)
        .peekable();
    match words.peek() {
        None => 0,
        Some(&(at, Class::EmptyLine)) => at,
        Some(&(at, first)) => words
            .take_while(|&(_, class)| class == first)
            .last()
            .map_or(at, |(i, _)| i),
    }
}

/// `e`: the last character of the word ending after the caret, else where the text ends.
pub fn word_end(input: &str, cursor: usize) -> usize {
    let mut rest = units(input, cursor, input.len())
        .skip(1)
        .skip_while(|&(_, class)| matches!(class, Class::Blank | Class::EmptyLine))
        .peekable();
    let Some(&(_, first)) = rest.peek() else {
        return input.len();
    };
    rest.take_while(|&(_, class)| class == first)
        .last()
        .map_or(cursor, |(i, _)| i)
}

/// `cw`: the last character of the word under the caret, or `None` on a blank.
pub fn word_end_here(input: &str, cursor: usize) -> Option<usize> {
    let mut rest = units(input, cursor, input.len()).peekable();
    let &(_, first) = rest.peek()?;
    if matches!(first, Class::Blank | Class::EmptyLine) {
        return None;
    }
    rest.take_while(|&(_, class)| class == first)
        .last()
        .map(|(i, _)| i)
}

/// `^`: the first non-blank character of the caret's line.
pub fn first_non_blank(input: &str, cursor: usize) -> usize {
    let (start, end) = line_bounds(input, cursor);
    input[start..end]
        .char_indices()
        .find(|&(_, c)| !c.is_whitespace())
        .map_or(end, |(i, _)| start + i)
}

/// Where `^`, `gg` and `G` land: the first non-blank of the caret's line, or its last blank on a blank line.
pub fn first_non_blank_caret(input: &str, cursor: usize) -> usize {
    first_non_blank(input, cursor).min(last_char(input, cursor))
}

/// `$`: the last character of the caret's line, where a Normal-mode caret rests.
pub fn last_char(input: &str, cursor: usize) -> usize {
    let (start, end) = line_bounds(input, cursor);
    match end > start {
        true => left(input, end),
        false => start,
    }
}

/// The start of the line `n` lines below the caret's, stopping at the last line; `None` when `n > 0`
/// and the caret is already on the last line, where Vim's counted `j`, `$` and `dd` fail.
pub(super) fn down(input: &str, cursor: usize, n: usize) -> Option<usize> {
    let mut at = line_bounds(input, cursor).0;
    if n > 0 && !input[at..].contains('\n') {
        return None;
    }
    for _ in 0..n {
        match input[at..].find('\n') {
            Some(i) => at += i + 1,
            None => break,
        }
    }
    Some(at)
}

/// The start of the line `n` lines above the caret's, stopping at the first line; `None` when `n > 0`
/// and the caret is already on the first line, where Vim's counted `k` fails.
pub(super) fn up(input: &str, cursor: usize, n: usize) -> Option<usize> {
    let mut at = line_bounds(input, cursor).0;
    if n > 0 && at == 0 {
        return None;
    }
    for _ in 0..n {
        if at == 0 {
            break;
        }
        at = line_bounds(input, at - 1).0;
    }
    Some(at)
}

/// The drawn column `j` and `k` aim at: the one kept from the last `j`, `k` or `$` (`usize::MAX` for line ends)
/// while the caret has not moved since, else the caret's.
pub(super) fn aimed_column(chat: &ChatInput) -> usize {
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    chat.vertical_column
        .filter(|kept| kept.cursor == cursor && kept.input_len == input.len())
        .map_or_else(
            || cells_width(&input[line_bounds(input, cursor).0..cursor], 0),
            |kept| kept.column,
        )
}

/// Where `j` or `k` aiming at `column` lands on the line starting at `line`: the character drawn there, or the
/// line's last one when it is shorter.
pub(super) fn same_column(input: &str, column: usize, line: usize) -> usize {
    cells(&input[line..line_bounds(input, line).1], 0)
        .find(|cell| cell.column + cell.width > column)
        .map_or_else(|| last_char(input, line), |cell| line + cell.byte)
}

/// The start of line `n` (from 1), or of the last line when there are fewer.
pub(super) fn line_start(input: &str, n: usize) -> usize {
    down(input, 0, n.saturating_sub(1)).unwrap_or(0)
}

/// `n` graphemes right of `cursor`, stopping at its line's end.
pub(super) fn right_on_line(input: &str, cursor: usize, n: usize) -> usize {
    let end = line_bounds(input, cursor).1;
    repeat(n, cursor, |at| if at < end { right(input, at) } else { at })
}

/// `n` graphemes left of `cursor`, stopping at its line's start.
pub(super) fn left_on_line(input: &str, cursor: usize, n: usize) -> usize {
    let start = line_bounds(input, cursor).0;
    repeat(
        n,
        cursor,
        |at| if at > start { left(input, at) } else { at },
    )
}

/// `step` applied `n` times from `at`.
pub(super) fn repeat(n: usize, at: usize, step: impl Fn(usize) -> usize) -> usize {
    (0..n).fold(at, |at, _| step(at))
}

/// Motions shared across Vim modes, moved `count` times; Visual mode may also move onto a line break.
pub(super) fn plan(vim: &mut Vim, chat: &ChatInput, c: char, count: Option<usize>) -> Option<Plan> {
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let start = line_bounds(input, cursor).0;
    let visual = matches!(vim.mode, Mode::Visual { .. });
    let last = |at: usize| match visual {
        true => line_bounds(input, at).1,
        false => last_char(input, at),
    };
    let n = count.unwrap_or(1);
    // Visual mode never recalls history, so its `j` and `k` stop at the draft's edges like counted ones.
    let vertical = |code| Plan {
        counted: count.is_some() || visual,
        ..Plan::keys(vec![KeyEvent::new(code, KeyModifiers::NONE); n])
    };
    Some(match c {
        'h' if cursor > start => Plan::caret(repeat(n, cursor, |at| match at > start {
            true => left(input, at),
            false => at,
        })),
        'l' if cursor < last(cursor) => Plan::caret(repeat(n, cursor, |at| match at < last(at) {
            true => right(input, at),
            false => at,
        })),
        'h' | 'l' => Plan::default(),
        'j' => vertical(KeyCode::Down),
        'k' => vertical(KeyCode::Up),
        'w' => Plan::caret(repeat(n, cursor, |at| {
            past_mention(chat, 'w', next_word_start(input, at))
        })),
        'b' => Plan::caret(repeat(n, cursor, |at| prev_word_start(input, at))),
        'e' => Plan::caret(repeat(n, cursor, |at| {
            past_mention(chat, 'e', word_end(input, at))
        })),
        '0' => Plan::caret(start),
        '^' => Plan::caret(first_non_blank_caret(input, cursor)),
        '$' => match down(input, cursor, n - 1) {
            Some(at) => Plan {
                eol: true,
                ..Plan::caret(last(at))
            },
            None => Plan::default(),
        },
        'G' => {
            let line = count.map_or(input.len(), |n| line_start(input, n));
            Plan::caret(first_non_blank_caret(input, line))
        }
        'g' => {
            vim.pending = Some(Pending::Operator('g'));
            vim.op_count = count;
            Plan::default()
        }
        'f' | 'F' | 't' | 'T' => {
            vim.pending = Some(Pending::Find(None, c));
            vim.op_count = count;
            Plan::default()
        }
        ';' | ',' => match vim.find {
            Some(last) => find::motion(chat, last.again(c == ','), n, true),
            None => Plan::default(),
        },
        _ => return None,
    })
}
