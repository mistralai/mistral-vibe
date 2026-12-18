//! Vim's `.`: repeating the last Normal-mode change, with its own count or a new one.

use vibe_rs::vim::Mode;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use crate::support::{ctrl, send_key};
use crate::vim::{app, assert_edit, type_keys};

/// `assert_edit` in a composer wide enough for `j` to move between lines.
#[track_caller]
fn assert_wide(text: &str, cursor: usize, keys: &str, want: (&str, usize)) {
    let mut a = app(Mode::Normal, text, cursor);
    a.view.input_area.width = 40;
    let (text, caret) = type_keys(&mut a, keys);
    assert_eq!((text.as_str(), caret), want);
}

#[test]
fn dot_repeats_the_last_change() {
    assert_edit("a b c d", 0, "dw.", ("c d", 0));
    assert_edit("one two", 0, "cwX⎋w.", ("X X", 2));
    assert_wide("ab\ncd", 0, "A,⎋j.", ("ab,\ncd,", 6));
    // The typing is replayed as typed, Backspace included.
    assert_edit("one two", 0, "ixy⌫z⎋w.", ("xzone xztwo", 7));
}

#[test]
fn a_count_on_dot_replaces_the_change_count() {
    assert_edit("a b c d e f", 0, "dw3.", ("e f", 0));
    assert_wide("ab\ncd", 0, "3ix⎋j0.", ("xxxab\nxxxcd", 8));
    assert_wide("ab\ncd", 0, "ix⎋j02.", ("xab\nxxcd", 5));
}

#[test]
fn dot_is_one_undo_step() {
    assert_edit("one two three", 0, "cwX⎋w.u", ("X two three", 2));
}

#[test]
fn an_x_that_took_nothing_is_still_the_change_dot_repeats() {
    assert_wide("abc\nabc", 0, "X.j.", ("abc\nabc", 4));
    assert_wide("abc\nabc", 0, "X.j$.", ("abc\nac", 5));
}

#[test]
fn dot_does_not_repeat_visual_mode_changes() {
    let mut a = app(Mode::Normal, "abcdef", 0);
    type_keys(&mut a, "xvld");
    assert_eq!(type_keys(&mut a, ".").0, "def");
    assert_edit("abc", 0, ".", ("abc", 0));
}

#[test]
fn dot_stops_when_its_command_fails() {
    // `cb` fails at the draft start, so the replay does not run `X` and Esc as Normal-mode keys.
    assert_edit("ab cd", 3, "cbX⎋0.", ("Xcd", 0));
    // `3c$` fails on the last line.
    assert_wide("one\ntwo", 0, "c$X⎋j3.", ("X\ntwo", 2));
}

#[test]
fn a_caret_move_restarts_what_dot_types_as_an_i() {
    // As in Vim, only the text typed after the move is repeated, and the count is dropped.
    assert_edit("X", 0, "ifoo←bar⎋$.", ("fobarobarX", 8));
    assert_edit("X", 0, "3ifoo←bar⎋", ("fobaroX", 4));
    assert_edit("one two", 0, "cwfoo←bar⎋w.", ("fobaro bartwo", 9));
}

#[test]
fn a_click_restarts_what_dot_types() {
    let mut a = app(Mode::Normal, "X", 0);
    type_keys(&mut a, "ifoo");
    vibe_rs::vim::clicked(&mut a);
    a.chat_input.cursor = 0;
    assert_eq!(type_keys(&mut a, "bar⎋$."), ("barfoobarX".to_owned(), 8));
}

#[test]
fn dot_types_text_pasted_during_the_insert_again() {
    let mut a = app(Mode::Normal, "X", 0);
    type_keys(&mut a, "ifoo");
    vibe_rs::input::handle_paste(&mut a, "bar".to_owned());
    assert_eq!(
        type_keys(&mut a, "baz⎋$."),
        ("foobarbazfoobarbazX".to_owned(), 17)
    );
}

#[test]
fn an_insert_count_types_its_text_in_one_undo_step() {
    assert_edit("x", 0, "3ifoo⎋u", ("x", 0));
    assert_edit("x", 0, "3ofoo⎋u", ("x", 0));
    let mut a = app(Mode::Normal, "x", 0);
    let (text, caret) = type_keys(&mut a, "9999ifoo⎋");
    assert_eq!((text.len(), caret), (29_998, 29_996));
}

#[test]
fn dot_types_ctrl_w_again_like_vim() {
    let mut a = app(Mode::Normal, "one two three", 0);
    type_keys(&mut a, "cwfoo bar");
    send_key(&mut a, ctrl('w'));
    assert_eq!(
        type_keys(&mut a, "baz⎋w."),
        ("foo baz foo baz three".to_owned(), 14)
    );
}

#[test]
fn an_insert_count_replays_a_session_it_cannot_type_in_one_go() {
    let mut a = app(Mode::Normal, "one two three", 0);
    type_keys(&mut a, "3ifoo bar");
    send_key(&mut a, ctrl('w'));
    assert_eq!(
        type_keys(&mut a, "baz⎋"),
        ("foo bazfoo bazfoo bazone two three".to_owned(), 20)
    );
    // The replay is not recorded again: `.` types the session's text three times, not nine.
    assert_eq!(
        type_keys(&mut a, "$.").0,
        "foo bazfoo bazfoo bazone two threfoo bazfoo bazfoo baze"
    );
}

#[test]
fn dot_and_a_count_paste_an_image_path_again_as_new_images() {
    let mut a = app(Mode::Normal, "X", 0);
    type_keys(&mut a, "3i");
    vibe_rs::input::handle_paste(&mut a, "/tmp/shot.png".to_owned());
    assert_eq!(
        type_keys(&mut a, "⎋").0,
        "[Image #1] [Image #2] [Image #3] X"
    );
    let mut b = app(Mode::Normal, "X", 0);
    type_keys(&mut b, "i");
    vibe_rs::input::handle_paste(&mut b, "/tmp/shot.png".to_owned());
    assert_eq!(type_keys(&mut b, "⎋$.").0, "[Image #1] [Image #2] X");
}

#[test]
fn a_selection_in_insert_mode_ends_what_dot_types_but_keeps_the_command() {
    let mut a = app(Mode::Normal, "one two", 0);
    type_keys(&mut a, "cwfoo");
    send_key(&mut a, KeyEvent::new(KeyCode::Left, KeyModifiers::SHIFT));
    assert_eq!(type_keys(&mut a, "x⎋").0, "fox two");
    assert_eq!(type_keys(&mut a, "w.").0, "fox foo");
}

#[test]
fn an_insert_count_is_dropped_when_a_selection_ended_the_session() {
    let mut a = app(Mode::Normal, "", 0);
    type_keys(&mut a, "3ifoo");
    send_key(&mut a, KeyEvent::new(KeyCode::Left, KeyModifiers::SHIFT));
    assert_eq!(type_keys(&mut a, "x⎋").0, "fox");
}

#[test]
fn dot_drops_an_insert_count_that_a_selection_dropped() {
    let mut a = app(Mode::Normal, "", 0);
    type_keys(&mut a, "3ifoo");
    send_key(&mut a, KeyEvent::new(KeyCode::Left, KeyModifiers::SHIFT));
    type_keys(&mut a, "x⎋");
    // `.` types the recorded `foo` once, not three times.
    assert_eq!(type_keys(&mut a, "0.").0, "foofox");
}

#[test]
fn a_replayed_paste_expands_the_paste_before_it_like_the_session_did() {
    let long = "z".repeat(1_200);
    let mut a = app(Mode::Normal, "", 0);
    type_keys(&mut a, "i");
    vibe_rs::input::handle_paste(&mut a, long.clone());
    // Pasting the same long text again shows the first paste in full.
    vibe_rs::input::handle_paste(&mut a, long.clone());
    let (session, _) = type_keys(&mut a, "⎋");
    assert_eq!(session, long);
    let (again, _) = type_keys(&mut a, ".");
    assert_eq!(again, format!("{long}{long}"));
}

#[test]
fn dot_of_an_insert_without_a_paste_keeps_the_paste_again_offer() {
    let long = "z".repeat(1_200);
    let mut a = app(Mode::Normal, "", 0);
    type_keys(&mut a, "i");
    vibe_rs::input::handle_paste(&mut a, long.clone());
    // An empty `i` session leaves the offer, and so does `.` repeating it.
    type_keys(&mut a, "⎋i⎋.a");
    vibe_rs::input::handle_paste(&mut a, long.clone());
    assert_eq!(a.chat_input.input, long);
}
