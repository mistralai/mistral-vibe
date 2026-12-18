//! Vim `p` and `P` in Normal and Visual modes: charwise and linewise registers, and register swaps.

use vibe_rs::vim::Mode;

use crate::vim::{app, assert_edit, type_keys};

#[test]
fn normal_put_after_and_before_the_caret() {
    // `xp` swaps two characters and lands on the put one.
    assert_edit("abc", 0, "xp", ("bac", 1));
    // A charwise put lands on its last character.
    assert_edit("one two three", 0, "dwwP", ("two one three", 7));
}

#[test]
fn normal_put_of_whole_lines() {
    // `ddp` swaps two lines; a linewise put lands on the put line's first non-blank.
    let mut swap = app(Mode::Normal, "one\ntwo", 0);
    assert_eq!(type_keys(&mut swap, "ddp"), ("two\none".to_owned(), 4));
    assert_eq!(swap.chat_input.kill_buffer, "one");
    assert_edit("one\ntwo\nthree", 4, "ddkP", ("two\none\nthree", 0));
}

#[test]
fn visual_put_replaces_the_selection_and_swaps_the_register() {
    let mut swap = app(Mode::Normal, "one two", 0);
    assert_eq!(type_keys(&mut swap, "dwvep"), ("one ".to_owned(), 3));
    assert_eq!(swap.chat_input.kill_buffer, "two");
    assert_eq!(swap.vim.mode, Mode::Normal);
    // `P` keeps the register, so the same text can be put again.
    let mut keep = app(Mode::Normal, "one two", 0);
    assert_eq!(type_keys(&mut keep, "dwveP"), ("one ".to_owned(), 3));
    assert_eq!(keep.chat_input.kill_buffer, "one ");
    // A linewise register replaces a linewise selection.
    let mut lines = app(Mode::Normal, "one\ntwo", 0);
    assert_eq!(type_keys(&mut lines, "ddVp"), ("one".to_owned(), 0));
    assert_eq!(lines.chat_input.kill_buffer, "two");
}

#[test]
fn visual_put_with_an_empty_register_deletes_the_selection_into_it() {
    let mut empty = app(Mode::Normal, "abc", 0);
    assert_eq!(type_keys(&mut empty, "vlp"), ("c".to_owned(), 0));
    assert_eq!(empty.chat_input.kill_buffer, "ab");
    // A count puts nothing more, not even line breaks between empty copies: the lines are deleted once.
    let mut once = app(Mode::Normal, "abc\nd", 0);
    let mut counted = app(Mode::Normal, "abc\nd", 0);
    assert_eq!(type_keys(&mut counted, "V3p"), type_keys(&mut once, "Vp"));
    assert_eq!(counted.chat_input.kill_buffer, "abc");
}

#[test]
fn a_count_on_visual_put_puts_the_register_that_many_times() {
    // As in Vim 9.1: a charwise register into a charwise selection repeats inline.
    let mut chars = app(Mode::Normal, "ab one", 0);
    assert_eq!(
        type_keys(&mut chars, "dwviw3p"),
        ("ab ab ab ".to_owned(), 8)
    );
    assert_eq!(chars.chat_input.kill_buffer, "one");
    // A linewise selection takes each copy as a line, whatever the register holds.
    let mut lines = app(Mode::Normal, "one\nab two", 4);
    assert_eq!(
        type_keys(&mut lines, "dwV3p"),
        ("one\nab \nab \nab ".to_owned(), 4)
    );
    let mut whole = app(Mode::Normal, "one\ntwo", 0);
    assert_eq!(type_keys(&mut whole, "ddV2P"), ("one\none".to_owned(), 0));
    // A linewise register into a charwise selection puts its lines that many times.
    let mut mixed = app(Mode::Normal, "L1\nab cd", 0);
    assert_eq!(
        type_keys(&mut mixed, "ddwviw2p"),
        ("ab \nL1\nL1\n".to_owned(), 4)
    );
}

#[test]
fn a_visual_put_too_large_for_the_composer_fails() {
    let line = "a".repeat(200);
    let mut a = app(Mode::Normal, &line, 0);
    assert_eq!(type_keys(&mut a, "yyV9999p").0, line);
    assert_eq!(a.vim.mode, Mode::Normal);
}
