//! Vim operator edge cases checked against Vim: exclusive spans across lines, failing motions, and undo carets.

use vibe_rs::vim::Mode;

use crate::support::{ctrl, send_key};
use crate::vim::{app, assert_edit, run, type_keys};

#[test]
fn a_failing_motion_cancels_its_operator() {
    // `b` at the text start fails, so `cb` changes nothing and stays in Normal mode.
    let mut a = app(Mode::Normal, "abc", 0);
    assert_eq!(type_keys(&mut a, "cbZ"), ("abc".to_owned(), 0));
    assert_eq!(a.vim.mode, Mode::Normal);
}

#[test]
fn exclusive_spans_ending_at_a_line_start_stop_on_the_line_before() {
    // `dw` from an empty line takes only its line break.
    assert_edit("one\n\n  two", 4, "dw", ("one\n  two", 6));
    // Starting in the indent and ending past blanks, `d` takes whole lines.
    assert_edit("a\nx\nUPPER", 0, "de", ("UPPER", 0));
    assert_edit("x\nword\n   ", 8, "db", ("x", 0));
    // `de` reaching an empty last line takes it too.
    assert_edit("   \nZ\n", 4, "de", ("   ", 2));
    // `c^` before the first non-blank changes up to it.
    assert_edit("  ab cd", 1, "c^Z⎋", (" Zab cd", 1));
}

#[test]
fn undo_and_redo_leave_the_caret_where_vim_does() {
    assert_edit("abc", 2, "Xu", ("abc", 1));
    assert_edit("ab\ncd", 1, "oX⎋u", ("ab\ncd", 1));
    assert_edit("one\n  two\nthree", 7, "ddu", ("one\n  two\nthree", 6));
    // Undoing a change of several lines lands on the second line, at the caret's column.
    assert_edit(
        "x\n\n  ab\n  cd\n  ef",
        6,
        "2ccZ⎋u",
        ("x\n\n  ab\n  cd\n  ef", 11),
    );
    let mut redo = app(Mode::Normal, "one,two;three", 4);
    type_keys(&mut redo, "cwZ⎋u");
    send_key(&mut redo, ctrl('r'));
    assert_eq!(redo.chat_input.input, "one,Z;three");
    assert_eq!(vibe_rs::vim::caret(&redo), 4);
}

#[test]
fn a_line_operator_up_never_leaves_the_caret_inside_a_mention() {
    // `k` from column 3 aims inside the mention `@a.txt`: undo of `dk`, and `yk`, land at its start.
    for keys in ["yk", "dku"] {
        let mut a = app(Mode::Normal, "@a.txt x\nabcdefgh", 12);
        a.chat_input.add_mention(0, 6);
        assert_eq!(
            type_keys(&mut a, keys),
            ("@a.txt x\nabcdefgh".to_owned(), 0)
        );
    }
}

#[test]
fn ge_and_g_underscore_after_an_operator_take_a_mention_whole() {
    // `ge` from `cd` lands inside the mention `@a.txt`: `dge` and `yge` take all of it.
    let mention = |keys: &str| {
        let mut a = app(Mode::Normal, "ab @a.txt cd", 10);
        a.chat_input.add_mention(3, 9);
        type_keys(&mut a, keys)
    };
    assert_eq!(mention("dge"), ("ab d".to_owned(), 3));
    assert_eq!(mention("ygeP"), ("ab @a.txt c@a.txt cd".to_owned(), 10));
    let mut a = app(Mode::Normal, "ab @a.txt", 3);
    a.chat_input.add_mention(3, 9);
    assert_eq!(type_keys(&mut a, "dg_"), ("ab ".to_owned(), 2));
    // Widened to the line start, a `dge` over lines that ends on the last character takes whole lines.
    let mut a = app(Mode::Normal, "@a.txt\nb", 7);
    a.chat_input.add_mention(0, 6);
    assert_eq!(type_keys(&mut a, "dge"), (String::new(), 0));
    assert!(a.chat_input.kill_linewise);
}

#[test]
fn dollar_keeps_the_caret_on_line_ends_across_lines() {
    let mut a = app(Mode::Normal, "abcdef\nxy\nlonger line", 0);
    a.view.input_area.width = 40;
    assert_eq!(type_keys(&mut a, "$j").1, 8);
    assert_eq!(type_keys(&mut a, "j").1, 20);
    assert_eq!(run("abc", 0, "$").1, 2);
}
