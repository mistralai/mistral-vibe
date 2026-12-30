//! Vim word motions (`w b e ge`) and, with `big`, their WORD forms (`W B E gE`), where any run of non-blanks is one word.

use unicode_width::UnicodeWidthChar;

use crate::utils::graphemes::split_graphemes;
use crate::utils::input_edit::is_word;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(in crate::vim) enum Class {
    Blank,
    Word,
    Punct,
    EmptyLine,
}

/// The graphemes of `input[from..to]` with their offset and class; an empty line is a word, and `big` joins punctuation.
pub(in crate::vim) fn units(
    input: &str,
    from: usize,
    to: usize,
    big: bool,
) -> impl Iterator<Item = (usize, Class)> + '_ {
    split_graphemes(&input[from..to]).map(move |(i, grapheme)| {
        let at = from + i;
        let base = grapheme.chars().find(|c| c.width() != Some(0));
        let class = match base.unwrap_or(' ') {
            '\n' if at == 0 || input[..at].ends_with('\n') => Class::EmptyLine,
            c if c.is_whitespace() => Class::Blank,
            c if big || is_word(c) => Class::Word,
            _ => Class::Punct,
        };
        (at, class)
    })
}

/// `w`: the start of the next word, crossing lines; the text end when there is none.
pub fn next_word_start(input: &str, cursor: usize, big: bool) -> usize {
    let mut rest = units(input, cursor, input.len(), big).peekable();
    if let Some((_, first)) = rest.next_if(|&(_, class)| class != Class::Blank) {
        if first != Class::EmptyLine {
            while rest.next_if(|&(_, class)| class == first).is_some() {}
        }
    }
    rest.find(|&(_, class)| class != Class::Blank)
        .map_or(input.len(), |(i, _)| i)
}

/// `b`: the start of the word before the caret.
pub fn prev_word_start(input: &str, cursor: usize, big: bool) -> usize {
    let before: Vec<_> = units(input, 0, cursor, big).collect();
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
pub fn word_end(input: &str, cursor: usize, big: bool) -> usize {
    let mut rest = units(input, cursor, input.len(), big)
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

/// `ge` moved `n` times: the last character of the word before the caret, stopping on an empty line or at the
/// text start, and whether it succeeded; as in Vim, it fails when a move starts at the text start.
pub fn prev_word_end(input: &str, cursor: usize, n: usize, big: bool) -> (usize, bool) {
    let units: Vec<_> = units(input, 0, input.len(), big).collect();
    // A caret past the text sits on an empty last line.
    let class = |i: usize| units.get(i).map_or(Class::EmptyLine, |&(_, class)| class);
    let at = |i: usize| units.get(i).map_or(input.len(), |&(at, _)| at);
    let mut i = units
        .iter()
        .position(|&(at, _)| at >= cursor)
        .unwrap_or(units.len());
    for _ in 0..n {
        if i == 0 {
            return (at(i), false);
        }
        let first = class(i);
        i -= 1;
        // Reaching the text start ends the motion there, whatever count is left.
        if matches!(first, Class::Word | Class::Punct) {
            while class(i) == first {
                if i == 0 {
                    return (0, true);
                }
                i -= 1;
            }
        }
        while class(i) == Class::Blank {
            if i == 0 {
                return (0, true);
            }
            i -= 1;
        }
    }
    (at(i), true)
}

/// `cw`: the last character of the word under the caret, or `None` on a blank.
pub fn word_end_here(input: &str, cursor: usize, big: bool) -> Option<usize> {
    let mut rest = units(input, cursor, input.len(), big).peekable();
    let &(_, first) = rest.peek()?;
    if matches!(first, Class::Blank | Class::EmptyLine) {
        return None;
    }
    rest.take_while(|&(_, class)| class == first)
        .last()
        .map(|(i, _)| i)
}
