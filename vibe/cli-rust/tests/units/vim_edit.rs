//! Vim Normal-mode operators, deletes and undo or redo in the composer.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use vibe_rs::vim::Mode;

use crate::support::{ctrl, send_key};
use crate::vim::{app, assert_edit, run, type_keys};

#[test]
fn the_normal_caret_stays_on_a_character_after_edits() {
    assert_edit("abc", 2, "xx", ("a", 0));
    assert_edit("hello world", 6, "Dx", ("hello", 4));
    assert_edit("hello world", 6, "d$", ("hello ", 5));
    assert_edit("ab cd\nef", 3, "dw", ("ab \nef", 2));
    assert_edit("abcdef\nxy", 9, "ggx", ("bcdef\nxy", 0));
}

#[test]
fn operators_delete_their_motion_span() {
    let edit = |cursor, keys| run("hello big world", cursor, keys).0;
    assert_eq!(edit(0, "dw"), "big world");
    assert_eq!(edit(0, "de"), " big world");
    assert_eq!(edit(6, "db"), "big world");
    assert_eq!(edit(6, "D"), "hello ");
    assert_eq!(edit(0, "x"), "ello big world");
    assert_eq!(edit(0, "X"), "hello big world");
    assert_eq!(edit(0, "dwu"), "hello big world");
    assert_eq!(run("ab\ncd", 1, "de").0, "a");
    assert_eq!(run("ab  ", 1, "de").0, "a");
    assert_eq!(run("a\n\nb", 2, "dw").0, "a\nb");
}

#[test]
fn delete_back_a_word_from_a_line_start_keeps_the_line_break() {
    assert_eq!(run("x ab\ncd", 5, "db").0, "x \ncd");
    assert_eq!(run("ab ef\ncd", 6, "db").0, "ab \ncd");
    assert_eq!(run("  ab  \ncd", 7, "db").0, "cd");
    assert_eq!(run("a\n\ncd", 3, "db").0, "a\ncd");
    assert_eq!(run("x ab\ncd", 5, "cbZ").0, "x Z\ncd");
    assert_eq!(run("  ab  \ncd", 7, "cbZ").0, "Z\ncd");
    assert_eq!(run("a\n\ncd", 3, "cbZ").0, "a\nZ\ncd");
}

#[test]
fn undo_restores_the_text_without_a_selection() {
    assert_eq!(run("hello world", 0, "dwuiZ").0, "Zhello world");
    assert_eq!(run("abc", 0, "xuiZ").0, "Zabc");
    let mut normal = app(Mode::Normal, "one\ntwo\nthree", 4);
    assert_eq!(type_keys(&mut normal, "ddddu").0, "one\nthree");
    assert_eq!(normal.chat_input.anchor, None);
    let mut insert = app(Mode::Normal, "hello world", 0);
    type_keys(&mut insert, "cw");
    send_key(
        &mut insert,
        KeyEvent::new(KeyCode::Char('z'), KeyModifiers::SUPER),
    );
    assert_eq!(type_keys(&mut insert, "X").0, "Xhello world");
}

#[test]
fn undo_reverts_one_normal_command_or_insert_session() {
    assert_eq!(run("one two three", 0, "dwdwu").0, "two three");
    assert_eq!(run("abc", 0, "xxu").0, "bc");
    let mut insert = app(Mode::Insert, "", 0);
    assert_eq!(type_keys(&mut insert, "abc⎋Adef⎋u").0, "abc");
}

#[test]
fn undo_after_insert_mode_restores_the_draft_ctrl_c_cleared() {
    let mut insert = app(Mode::Insert, "", 0);
    type_keys(&mut insert, "hello");
    send_key(&mut insert, ctrl('c'));
    assert_eq!(type_keys(&mut insert, "⎋u").0, "hello");
}

#[test]
fn undo_reverts_a_change_with_the_text_typed_after_it() {
    assert_eq!(run("hello world", 0, "cwhi⎋u").0, "hello world");
    assert_eq!(run("hello world", 0, "Chi⎋u").0, "hello world");
    assert_eq!(run("ab", 0, "oxy⎋u").0, "ab");
    assert_eq!(run("ab", 0, "Oxy⎋u").0, "ab");
    assert_eq!(run("hello world", 0, "cwhi⎋uiZ").0, "Zhello world");
    let mut insert = app(Mode::Insert, "", 0);
    assert_eq!(type_keys(&mut insert, "abx⌫c⎋u").0, "");
    let mut redo = app(Mode::Normal, "hello world", 0);
    type_keys(&mut redo, "cwhi⎋u");
    send_key(&mut redo, ctrl('r'));
    assert_eq!(redo.chat_input.input, "hi world");
}

#[test]
fn undo_and_redo_in_insert_mode_do_not_fold_earlier_edits_into_the_session() {
    let super_key = |c| KeyEvent::new(KeyCode::Char(c), KeyModifiers::SUPER);
    let mut insert = app(Mode::Insert, "one two three", 13);
    type_keys(&mut insert, "⎋0dwdwA x");
    for c in "zzzyy".chars() {
        send_key(&mut insert, super_key(c));
    }
    assert_eq!(insert.chat_input.input, "three");
    assert_eq!(type_keys(&mut insert, "y⎋u").0, "three");
}

#[test]
fn ctrl_r_redoes_in_normal_mode_even_with_voice_mode() {
    let mut normal = app(Mode::Normal, "hello world", 0);
    normal.voice.mode_enabled = true;
    type_keys(&mut normal, "dwu");
    send_key(&mut normal, ctrl('r'));
    assert_eq!(normal.chat_input.input, "world");
    assert!(normal.reverse_search.is_none());
}

#[test]
fn ctrl_r_cancels_a_pending_operator() {
    let mut normal = app(Mode::Normal, "hello world", 0);
    type_keys(&mut normal, "dwud");
    send_key(&mut normal, ctrl('r'));
    assert_eq!(normal.chat_input.input, "hello world");
    assert_eq!(type_keys(&mut normal, "w"), ("hello world".to_owned(), 6));
}

#[test]
fn delete_line_removes_one_newline_and_lands_on_the_first_non_blank() {
    assert_edit("one\ntwo", 0, "dd", ("two", 0));
    assert_edit("one\ntwo", 4, "dd", ("one", 0));
    assert_edit("abcdef\n  two", 5, "dd", ("  two", 2));
    assert_edit("a\n  b\nc", 0, "jdd", ("a\nc", 2));
    assert_edit("one\n", 4, "dd", ("one", 0));
    assert_edit("only", 2, "dd", ("", 0));
}

#[test]
fn change_operators_delete_then_insert() {
    let mut normal = app(Mode::Normal, "hello big", 0);
    assert_eq!(type_keys(&mut normal, "cw").0, " big");
    assert_eq!(normal.vim.mode, Mode::Insert);
    assert_eq!(run("ab cd", 1, "cwX").0, "aX cd");
    assert_eq!(run("ab   cd", 2, "cwX").0, "abXcd");
    assert_eq!(run("hello big", 6, "cc").0, "");
    assert_eq!(run("hello big", 2, "C").0, "he");
}

#[test]
fn substitute_deletes_character_or_line_and_enters_insert() {
    let mut normal = app(Mode::Normal, "hello", 1);
    assert_eq!(type_keys(&mut normal, "s").0, "hllo");
    assert_eq!(normal.vim.mode, Mode::Insert);
    assert_eq!(run("hello", 1, "sa").0, "hallo");
    assert_eq!(run("abc", 2, "sZ").0, "abZ");
    assert_eq!(run("", 0, "sa").0, "a");
    assert_eq!(run("cafe\u{301}", 3, "sx").0, "cafx");
    assert_eq!(run("hello", 1, "sXY⎋u").0, "hello");

    let mut line = app(Mode::Normal, "one\ntwo\nthree", 5);
    assert_eq!(type_keys(&mut line, "S").0, "one\n\nthree");
    assert_eq!(line.vim.mode, Mode::Insert);
    assert_eq!(run("one\ntwo\nthree", 5, "SX").0, "one\nX\nthree");
    assert_eq!(run("", 0, "Sa").0, "a");
    assert_eq!(run("hello big", 6, "SXY⎋u").0, "hello big");
}

#[test]
fn replace_char_replaces_in_place_and_stays_in_normal_mode() {
    let mut normal = app(Mode::Normal, "hello", 1);
    assert_eq!(type_keys(&mut normal, "ra"), ("hallo".to_owned(), 1));
    assert_eq!(normal.vim.mode, Mode::Normal);
    assert_edit("abc", 2, "rZ", ("abZ", 2));
    assert_edit("hello", 0, "ri", ("iello", 0));
    assert_edit("hello", 0, "rr", ("rello", 0));
    assert_edit("cafe\u{301}", 3, "rx", ("cafx", 3));
    assert_edit("ab", 0, "r€", ("€b", 0));
    assert_edit("", 0, "ra", ("", 0));
    assert_edit("a\n\nb", 2, "rx", ("a\n\nb", 2));
    assert_edit("hello", 1, "r⎋l", ("hello", 2));
    assert_edit("hello", 1, "r⌫l", ("hello", 2));
    assert_eq!(run("hello", 1, "rau").0, "hello");
    // Tab replaces with a Tab, in Normal and Visual mode.
    for (keys, want) in [("r", "\tbc"), ("2r", "\t\tc"), ("vlr", "\t\tc")] {
        let mut tab = app(Mode::Normal, "abc", 0);
        type_keys(&mut tab, keys);
        send_key(&mut tab, KeyEvent::new(KeyCode::Tab, KeyModifiers::NONE));
        assert_eq!(tab.chat_input.input, want, "{keys}");
    }

    let mut redo = app(Mode::Normal, "hello", 1);
    type_keys(&mut redo, "rau");
    send_key(&mut redo, ctrl('r'));
    assert_eq!(redo.chat_input.input, "hallo");

    let mut ctrl_h = app(Mode::Normal, "hello", 1);
    type_keys(&mut ctrl_h, "r");
    send_key(&mut ctrl_h, ctrl('h'));
    assert_eq!(ctrl_h.chat_input.input, "hello");
    assert_eq!(ctrl_h.vim.pending, None);

    let mut enter = app(Mode::Normal, "hello", 1);
    type_keys(&mut enter, "r");
    send_key(
        &mut enter,
        KeyEvent::new(KeyCode::Enter, KeyModifiers::NONE),
    );
    assert_eq!(enter.chat_input.input, "hello");
    assert_eq!(enter.vim.pending, None);
}

#[test]
fn replace_char_on_a_mention_stays_on_the_new_character() {
    let replaced = |text: &str, end, keys| {
        let mut normal = app(Mode::Normal, text, 0);
        normal.chat_input.add_mention(0, end);
        type_keys(&mut normal, keys)
    };
    assert_eq!(replaced("@a.txt hello", 6, "rx"), ("x hello".to_owned(), 0));
    assert_eq!(replaced("@a.txt hello", 6, "rxx"), (" hello".to_owned(), 0));
    assert_eq!(
        replaced("[Pasted 1200 characters] cd", 24, "rqx"),
        (" cd".to_owned(), 0)
    );
    let mut middle = app(Mode::Normal, "hi @a.txt there", 3);
    middle.chat_input.add_mention(3, 9);
    assert_eq!(type_keys(&mut middle, "rzx"), ("hi  there".to_owned(), 3));
}

#[test]
fn delete_to_first_non_blank_on_a_blank_line_keeps_its_last_blank() {
    assert_eq!(run("   ", 0, "d^").0, " ");
    assert_eq!(run("   ", 0, "c^").0, " ");
    assert_eq!(run("  hi", 3, "d^").0, "  i");
}

#[test]
fn word_motions_treat_a_paste_placeholder_as_one_word() {
    let text = "ab [Pasted 1200 characters] cd";
    let placed = |keys| {
        let mut normal = app(Mode::Normal, text, 0);
        normal.chat_input.add_mention(3, 27);
        type_keys(&mut normal, keys)
    };
    assert_eq!(placed("ww").1, 28);
    assert_eq!(placed("eee").1, 29);
    assert_eq!(placed("wwx").0, "ab [Pasted 1200 characters] d");
}

#[test]
fn word_motions_treat_a_mention_and_what_touches_it_as_one_word() {
    // As Vim does with the mention's blanks as `_`; a caret Vim leaves inside the mention rests on its start.
    let typed = |text: &str, (start, end), at, keys| {
        let mut normal = app(Mode::Normal, text, at);
        normal.chat_input.add_mention(start, end);
        type_keys(&mut normal, keys)
    };
    let glued = "ab [Pasted 1200 characters]x.y cd";
    assert_eq!(typed(glued, (3, 27), 0, "2W").1, 31);
    assert_eq!(typed(glued, (3, 27), 0, "2E").1, 29);
    assert_eq!(typed(glued, (3, 27), 0, "d2W").0, "cd");
    assert_eq!(typed(glued, (3, 27), 0, "d2E").0, " cd");
    assert_eq!(typed(glued, (3, 27), 3, "dE").0, "ab  cd");
    assert_eq!(typed(glued, (3, 27), 3, "cEX⎋").0, "ab X cd");
    assert_eq!(typed(glued, (3, 27), 3, "cWX⎋").0, "ab X cd");
    let touching = "a[Pasted 1200 characters]b c";
    assert_eq!(typed(touching, (1, 25), 0, "dE").0, " c");
    assert_eq!(typed(touching, (1, 25), 0, "cWX⎋").0, "X c");
    assert_eq!(typed(touching, (1, 25), 27, "B").1, 0);
    assert_eq!(typed(touching, (1, 25), 27, "dB").0, "c");
    let alone = "ab [Pasted 1200 characters] cd";
    assert_eq!(typed(alone, (3, 27), 0, "2E").1, 3);
    assert_eq!(typed(alone, (3, 27), 0, "3E").1, 29);
    assert_eq!(typed(alone, (3, 27), 28, "2B").1, 0);
    assert_eq!(typed(alone, (3, 27), 28, "2gE").1, 1);
    assert_eq!(typed(alone, (3, 27), 28, "v2Bd").0, "d");
    // From a mention's start the `E` motion goes past it, while `dE` takes the mention alone.
    assert_eq!(typed(alone, (3, 27), 3, "E").1, 29);
    assert_eq!(typed(alone, (3, 27), 3, "dE").0, "ab  cd");
    assert_eq!(typed(alone, (3, 27), 3, "vEd").0, "ab ");
    let path = "ab @src/a.txt cd";
    assert_eq!(typed(path, (3, 13), 0, "2E").1, 3);
    assert_eq!(typed(path, (3, 13), 0, "v2Ed").0, " cd");
    // A macOS screenshot path holds U+202F, a blank too.
    let shot = "ab @'/tmp/Shot 10.00\u{202f}AM.png' cd";
    assert_eq!(typed(shot, (3, 30), 0, "2W").1, 31);
    assert_eq!(typed(shot, (3, 30), 0, "3E").1, 32);
    assert_eq!(typed(shot, (3, 30), 31, "2B").1, 0);
    assert_eq!(typed(shot, (3, 30), 31, "d2B").0, "cd");
    // `B` that cannot reach a WORD start before an empty first line cancels the operator.
    let first = "\n[Pasted 1200 characters] x";
    assert_eq!(typed(first, (1, 25), 26, "d3B"), (first.to_owned(), 0));
    // `E` going on from one placeholder stops on the next one's start.
    let two = "[Pasted 1200 characters]\n[Pasted 1200 characters]";
    let mut both = app(Mode::Normal, two, 0);
    both.chat_input.add_mention(0, 24);
    both.chat_input.add_mention(25, 49);
    assert_eq!(type_keys(&mut both, "E").1, 25);
    // A WORD ending on a mention's multi-byte blank still ends on a character.
    let tail = "ab [x\u{202f} cd";
    assert_eq!(typed(tail, (3, 8), 3, "dE"), ("ab  cd".to_owned(), 3));
    for keys in ["dE", "cEZ⎋", "yEP", "cWZ⎋", "E", "v2Ed"] {
        typed(tail, (3, 8), 3, keys);
    }
    for keys in ["dgE", "gE", "d2gE", "B", "2B"] {
        typed(tail, (3, 8), 9, keys);
    }
}

#[test]
fn delete_word_takes_a_mention_and_its_trailing_blank() {
    let deleted = |text: &str, end, keys| {
        let mut normal = app(Mode::Normal, text, 0);
        normal.chat_input.add_mention(0, end);
        type_keys(&mut normal, keys).0
    };
    assert_eq!(deleted("@a.txt hello", 6, "dw"), "hello");
    assert_eq!(deleted("[Pasted 1200 characters] cd", 24, "dw"), "cd");
    assert_eq!(deleted("@a.txt\nhello", 6, "dw"), "\nhello");
    assert_eq!(deleted("@a.txt hello", 6, "cwX"), "X hello");
}
