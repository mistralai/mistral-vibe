//! Applying vim edits, the unnamed register and caret moves to the composer.

use std::borrow::Cow;

use super::motion::{first_non_blank, last_char, left, next_word_start, word_end};
use super::plan::{Edit, Land};
use super::Mode;
use crate::app::{App, ChatInput, VerticalColumn};
use crate::chat_input::clamp_offset;
use crate::edit_history::Snapshot;

/// Apply `edit` as one undoable edit, which undo and redo leave at `undo_at`.
pub(super) fn apply(app: &mut App, edit: Edit, undo_at: usize) {
    let Edit {
        from,
        to,
        text,
        land,
    } = edit;
    app.chat_input.cursor = undo_at;
    app.chat_input.anchor = None;
    let before = Snapshot::capture(&app.chat_input);
    crate::input::reset_history_state(app);
    crate::long_paste::dismiss(app);
    app.chat_input.scroll = None;
    app.chat_input.vertical_column = None;
    app.chat_input
        .edit_atomically(None, |input, cursor, anchor| {
            input.replace_range(from..to, "");
            (*cursor, *anchor) = (from, None);
        });
    let start = app.chat_input.cursor;
    crate::composer_yank::insert(app, &text);
    let end = app.chat_input.cursor;
    app.chat_input
        .record_edit(before, false, crate::clock::now());
    crate::completion_manager::input_changed(app);
    let input = &app.chat_input.input;
    let to = match land {
        Land::Start => start,
        Land::End => end,
        Land::Last => left(input, end).max(start),
        Land::Line(at) => first_non_blank(input, clamp_offset(input, at)),
    };
    move_caret(app, to);
}

/// Fill the unnamed register (the kill buffer) with `from..to`, as whole lines when `lines`.
pub(super) fn store(app: &mut App, (from, to, lines): (usize, usize, bool)) {
    let chat = &mut app.chat_input;
    let (from, to) = chat.mentions.widen(from, to);
    let text = chat.mentions.expanded_range(&chat.input, from, to);
    chat.kill_buffer = text;
    chat.kill_linewise = lines;
}

/// Copy the register to the clipboard, with the copied notice.
pub(super) fn copy(app: &mut App) {
    let text = app.chat_input.kill_buffer.clone();
    if !text.is_empty() {
        crate::ui::notice::copied(app, &text);
    }
}

/// Put the caret at byte offset `to`, dropping any selection.
pub(super) fn move_caret(app: &mut App, to: usize) {
    app.chat_input.scroll = None;
    app.chat_input.vertical_column = None;
    app.chat_input.anchor = None;
    let from = app.chat_input.cursor;
    app.chat_input.cursor = to;
    app.chat_input.snap_cursor(from);
    crate::input::mark_cursor_moved(app);
    crate::completion_manager::refresh(app);
}

/// Make `j` and `k` keep the caret at line ends, as after `$`.
pub(super) fn stick_to_line_ends(chat: &mut ChatInput) {
    chat.vertical_column = Some(VerticalColumn {
        cursor: chat.cursor,
        input_len: chat.input.len(),
        column: usize::MAX,
    });
}

/// Where `w` or `e` lands when its target `to` is inside a mention, which counts as one word.
pub(super) fn past_mention(chat: &ChatInput, motion: char, to: usize) -> usize {
    let Some((_, end)) = chat.mentions.around(to) else {
        return to;
    };
    let input = &chat.input;
    match motion {
        'w' if input[end..].starts_with(|c: char| !c.is_whitespace()) => end,
        'w' => next_word_start(input, end, false),
        _ => word_end(input, left(input, end), false),
    }
}

/// The text word motions read: for WORDs, a mention's blanks become a non-blank of the same byte length.
/// Grapheme boundaries hold only while no mention blank shares a cluster with another character, as `\r\n` does.
pub(super) fn word_text(chat: &ChatInput, big: bool) -> Cow<'_, str> {
    let input = chat.input.as_str();
    let spans = match big {
        true => chat.mentions.spans(input),
        false => &[],
    };
    if spans.is_empty() {
        return Cow::Borrowed(input);
    }
    let mut text = input.to_owned();
    for mention in spans {
        let masked: String = input[mention.start..mention.end]
            .chars()
            .map(|c| match (c.is_whitespace(), c.len_utf8()) {
                (false, _) => c,
                (true, 1) => '_',
                (true, 2) => '\u{a8}',
                (true, _) => '\u{203f}',
            })
            .collect();
        text.replace_range(mention.start..mention.end, &masked);
    }
    Cow::Owned(text)
}

/// `E` from `at` over `word_text`: a WORD ending inside a mention stops on it, or goes past it from there.
pub(super) fn big_word_end(chat: &ChatInput, text: &str, at: usize) -> usize {
    let on_mention = |to: usize| chat.mentions.around(to).map_or(to, |(start, _)| start);
    let to = word_end(text, at, true);
    match chat.mentions.around(to) {
        Some((start, _)) if at >= start => on_mention(word_end(text, to, true)),
        _ => on_mention(to),
    }
}

/// The caret as Normal mode shows it: on a character, never past its line's end; Visual mode may also rest on the line break.
pub fn caret(app: &App) -> usize {
    let chat = &app.chat_input;
    let cursor = clamp_offset(&chat.input, chat.cursor);
    match normal_caret(app) && !matches!(app.vim.mode, Mode::Visual { .. }) {
        true => cursor.min(last_char(&chat.input, cursor)),
        false => cursor,
    }
}

/// Whether Normal or Visual mode holds the composer caret, drawn as a block on a character.
pub fn normal_caret(app: &App) -> bool {
    app.vim.enabled
        && app.vim.mode != Mode::Insert
        && app.chat_input.anchor.is_none()
        && crate::input::composer_owns_key(app)
}

/// Move a Normal-mode caret left past a line end back onto the last character.
pub(super) fn settle(app: &mut App) {
    let last = caret(app);
    let chat = &mut app.chat_input;
    if last == chat.cursor {
        return;
    }
    // A recalled entry stays unmoved, so the next `k` recalls the entry before it.
    if chat.cursor_pos_after_load == Some(chat.cursor) {
        chat.cursor_pos_after_load = Some(last);
    }
    // `j` and `k` keep aiming at their column from the settled caret.
    let kept = chat
        .vertical_column
        .filter(|kept| kept.cursor == chat.cursor)
        .map(|kept| VerticalColumn {
            cursor: last,
            ..kept
        });
    move_caret(app, last);
    app.chat_input.vertical_column = kept;
}
