//! Vim `f`, `F`, `t`, `T`, `;` and `,`: finding a character on the caret's line, alone, after an operator, in
//! Visual mode and under `.`.

use vibe_rs::vim::Mode;

use crate::vim::{app, assert_edit, type_keys};

#[test]
fn find_and_till_move_on_the_caret_line() {
    assert_edit("a.b.c.d", 0, "f.", ("a.b.c.d", 1));
    assert_edit("a.b.c.d", 0, "2f.", ("a.b.c.d", 3));
    assert_edit("a.b.c.d", 6, "F.", ("a.b.c.d", 5));
    assert_edit("a.b.c.d", 0, "t.", ("a.b.c.d", 0));
    assert_edit("a.b.c.d", 2, "t.", ("a.b.c.d", 2));
    assert_edit("a.b.c.d", 6, "2T.", ("a.b.c.d", 4));
    // Too few matches, or a match on another line only, leaves the caret.
    assert_edit("a.b.c.d", 0, "4f.", ("a.b.c.d", 0));
    assert_edit("ab\nx.", 0, "f.", ("ab\nx.", 0));
    assert_edit("a\tb", 0, "f\tD", ("a", 0));
}

#[test]
fn finds_on_multibyte_text() {
    assert_edit("x 日本 語 y", 0, "f語", ("x 日本 語 y", 9));
    assert_edit("x 日本 語 y", 13, "T本", ("x 日本 語 y", 8));
    assert_edit("x 日本 語 y", 0, "d2f ", ("語 y", 0));
    assert_edit("x 日本 語 y", 0, "ct語Z⎋", ("Z語 y", 0));
}

#[test]
fn semicolon_and_comma_repeat_the_last_find() {
    assert_edit("a.b.c.d", 0, "f.;", ("a.b.c.d", 3));
    assert_edit("a.b.c.d", 0, "f.;;,", ("a.b.c.d", 3));
    assert_edit("a.b.c.d", 6, "F.;,", ("a.b.c.d", 5));
    // After `t`, `;` moves on past the character the caret stopped before.
    assert_edit("xaxbx", 0, "tx;", ("xaxbx", 3));
    assert_edit("a.b.c.d", 0, "f.2;", ("a.b.c.d", 5));
    // With no find yet, `;` does nothing.
    assert_edit("a.b", 0, ";", ("a.b", 0));
}

#[test]
fn an_operator_takes_what_a_find_moves_across() {
    // A forward find takes its character, a backward one stops at the caret.
    assert_edit("one.two.three", 0, "df.", ("two.three", 0));
    assert_edit("one.two.three", 0, "dt.", (".two.three", 0));
    assert_edit("one.two.three", 12, "dF.", ("one.twoe", 7));
    assert_edit("one.two.three", 12, "dT.", ("one.two.e", 8));
    // `t` right before its character still takes the caret's; `T` right after it takes nothing.
    assert_edit("abxd", 1, "dtx", ("axd", 1));
    assert_edit("axbd", 2, "dTx", ("axbd", 2));
    assert_edit("a.b.c.d", 0, "d2f.", ("c.d", 0));
    // A find that fails cancels the operator.
    assert_edit("abc", 0, "dfz", ("abc", 0));
    assert_edit("one.two", 0, "ct.X⎋", ("X.two", 0));
    let mut yank = app(Mode::Normal, "one.two", 4);
    assert_eq!(type_keys(&mut yank, "yF."), ("one.two".to_owned(), 3));
    assert_eq!(yank.chat_input.kill_buffer, ".");
    // `d;` and `d,` move with the last find.
    assert_edit("a.b.c.d", 0, "f.0d;", ("b.c.d", 0));
}

#[test]
fn dot_repeats_a_find_operator_but_semicolon_keeps_the_last_typed_find() {
    // `.` repeats `dfa`, yet `;` still finds the `b` typed after it, as in Vim.
    assert_edit("1a2b3a4b5a6b", 0, "dfafb.;", ("24b5a6b", 2));
}

#[test]
fn visual_mode_finds_and_esc_cancels_only_the_pending_find() {
    assert_edit("one.two", 0, "vf.d", ("two", 0));
    let mut find = app(Mode::Normal, "abcdef", 0);
    type_keys(&mut find, "vf⎋");
    assert!(matches!(find.vim.mode, Mode::Visual { .. }));
    assert_eq!(type_keys(&mut find, "ld"), ("cdef".to_owned(), 0));
    // `r` waiting for its character is cancelled the same way.
    assert_edit("abcdef", 0, "vr⎋ld", ("cdef", 0));
    // Esc after a count ends Visual mode.
    let mut count = app(Mode::Normal, "abcdef", 0);
    type_keys(&mut count, "v3⎋");
    assert_eq!(count.vim.mode, Mode::Normal);
}
