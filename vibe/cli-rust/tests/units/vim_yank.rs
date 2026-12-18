//! Vim's `y` operator in Normal mode: `y{motion}`, `yy`, `Y` and `y` with a word object.

use vibe_rs::vim::Mode;

use crate::support::{ctrl, send_key};
use crate::vim::{app, assert_edit, type_keys};

/// Type `keys` from `cursor` in `text`; returns the drawn caret and the register, the text staying as it was.
fn yank(text: &str, cursor: usize, keys: &str) -> (usize, String) {
    let mut a = app(Mode::Normal, text, cursor);
    let (after, caret) = type_keys(&mut a, keys);
    assert_eq!(after, text);
    (caret, a.chat_input.kill_buffer)
}

#[test]
fn yank_a_motion_leaves_the_caret_at_its_start() {
    assert_eq!(yank("hello big world", 6, "yw"), (6, "big ".to_owned()));
    assert_eq!(yank("hello big world", 10, "yb"), (6, "big ".to_owned()));
    assert_eq!(yank("hello big world", 7, "y$"), (7, "ig world".to_owned()));
    assert_eq!(yank("hello big world", 7, "yiw"), (6, "big".to_owned()));
    // The yank puts back with `P` before the caret.
    assert_edit("hello big world", 6, "ywP", ("hello big big world", 9));
}

#[test]
fn yank_whole_lines() {
    let mut down = app(Mode::Normal, "one\ntwo", 0);
    down.view.input_area.width = 40;
    assert_eq!(
        type_keys(&mut down, "yyjp"),
        ("one\ntwo\none".to_owned(), 8)
    );
    assert_edit("one\ntwo", 4, "Yp", ("one\ntwo\ntwo", 8));
    let mut a = app(Mode::Normal, "one\ntwo\nthree", 0);
    assert_eq!(
        type_keys(&mut a, "2yyGp"),
        ("one\ntwo\nthree\none\ntwo".to_owned(), 14)
    );
    assert_eq!(a.chat_input.kill_buffer, "one\ntwo");
}

#[test]
fn yank_neither_edits_nor_becomes_the_change_dot_repeats() {
    let mut a = app(Mode::Normal, "a b c", 0);
    type_keys(&mut a, "xyw");
    assert_eq!(type_keys(&mut a, "."), ("b c".to_owned(), 0));
}

#[test]
fn a_kill_in_insert_mode_makes_the_register_characterwise() {
    // `yy` stores "foo" as a line; Ctrl+U then kills the same text, which `p` puts as characters.
    let mut a = app(Mode::Normal, "foo", 0);
    type_keys(&mut a, "yyA");
    send_key(&mut a, ctrl('u'));
    assert_eq!(type_keys(&mut a, "⎋p"), ("foo".to_owned(), 2));
}

#[test]
fn a_put_too_large_for_the_composer_fails() {
    let line = "a".repeat(200);
    assert_edit(&line, 0, "yy9999p", (&line, 0));
}

#[test]
fn a_word_delete_into_a_mention_deletes_and_stores_the_whole_mention() {
    // `db` from just after a mention lands inside it: the delete and the register both take all of it.
    let mut a = app(Mode::Normal, "ab @src/x.rs z", 13);
    a.chat_input.add_mention(3, 12);
    assert_eq!(type_keys(&mut a, "db").0, "ab z");
    assert_eq!(a.chat_input.kill_buffer, "@src/x.rs ");
    assert_eq!(type_keys(&mut a, "p").0, "ab z@src/x.rs ");
}
