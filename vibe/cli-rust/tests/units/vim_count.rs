//! Vim counts before a command or its motion: motions, operators, edits, puts, undo and Insert mode.

use vibe_rs::vim::{Mode, Pending};

use crate::support::{ctrl, send_key};
use crate::vim::{app, assert_edit, run, type_keys};

#[test]
fn counts_repeat_motions_and_multiply_across_operators() {
    assert_eq!(run("one two three four", 0, "3w").1, 14);
    assert_eq!(run("one\ntwo\nthree", 4, "3G").1, 8);
    assert_eq!(run("one\ntwo\nthree", 0, "2$").1, 6);
    assert_edit("one two three four", 0, "d2w", ("three four", 0));
    assert_edit("one two three four", 0, "2d2w", ("", 0));
    assert_edit("one two three four", 4, "c2wX⎋", ("one X four", 4));
    assert_edit("one two three", 0, "2daw", ("three", 0));
}

#[test]
fn a_count_waits_with_the_command_and_a_bare_zero_moves() {
    let mut a = app(Mode::Normal, "abc def", 4);
    type_keys(&mut a, "2");
    assert_eq!(a.vim.pending, Some(Pending::Count));
    type_keys(&mut a, "⎋");
    assert_eq!(a.vim.pending, None);
    // The count was dropped with the command: `x` deletes one character.
    assert_eq!(type_keys(&mut a, "x").0, "abc ef");
    assert_eq!(run("abc def", 4, "0").1, 0);
}

#[test]
fn counted_edits_take_that_many_characters_or_lines() {
    assert_edit("one two three four", 0, "3x", (" two three four", 0));
    assert_edit("abcd", 0, "3rQ", ("QQQd", 2));
    // Without enough characters `r` fails.
    assert_edit("abcd", 0, "5rQ", ("abcd", 0));
    assert_edit("one\ntwo\nthree", 0, "2dd", ("three", 0));
    assert_edit("one\ntwo\nthree", 0, "2D", ("three", 0));
    // From the last line a counted `dd` fails, as in Vim.
    assert_edit("one\ntwo\nthree", 8, "2dd", ("one\ntwo\nthree", 8));
}

#[test]
fn counted_inserts_type_their_text_again() {
    assert_edit("ab", 0, "3ia⎋", ("aaaab", 2));
    assert_edit("ab", 0, "2oN⎋", ("ab\nN\nN", 5));
}

#[test]
fn counted_undo_and_redo() {
    assert_edit("abc", 0, "xxx2u", ("bc", 0));
    let mut a = app(Mode::Normal, "abc", 0);
    type_keys(&mut a, "xxx3u2");
    send_key(&mut a, ctrl('r'));
    assert_eq!(a.chat_input.input, "c");
}

#[test]
fn counted_visual_motions_and_objects() {
    assert_edit("one two three", 0, "v2ed", (" three", 0));
    assert_edit("one two three", 0, "v2iwd", ("two three", 0));
}

#[test]
fn a_counted_j_stops_at_the_draft_end_without_recalling_history() {
    let mut a = app(Mode::Normal, "one\ntwo", 0);
    a.view.input_area.width = 40;
    a.chat_input.history.add("older prompt");
    assert_eq!(type_keys(&mut a, "5j"), ("one\ntwo".to_owned(), 4));
}

#[test]
fn a_counted_k_fails_on_the_first_line_without_recalling_history() {
    let mut a = app(Mode::Normal, "one\ntwo", 0);
    a.view.input_area.width = 40;
    a.chat_input.history.add("older prompt");
    assert_eq!(type_keys(&mut a, "3k"), ("one\ntwo".to_owned(), 0));
    let mut b = app(Mode::Normal, "one\ntwo", 4);
    b.view.input_area.width = 40;
    b.chat_input.history.add("older prompt");
    assert_eq!(type_keys(&mut b, "3j"), ("one\ntwo".to_owned(), 4));
    // A count of one is still a count: `1j` on the last line fails too.
    assert_eq!(type_keys(&mut b, "1j"), ("one\ntwo".to_owned(), 4));
}
