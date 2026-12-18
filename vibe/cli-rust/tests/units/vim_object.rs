//! Vim word text objects (`iw`, `aw`, `iW`, `aW`) after `d` and `c`, and in Visual mode.

use vibe_rs::vim::{Mode, VisualKind};

use crate::vim::{app, assert_edit, type_keys};

#[test]
fn delete_and_change_a_word_object() {
    let mut inner = app(Mode::Normal, "hello big world", 7);
    assert_eq!(type_keys(&mut inner, "diw"), ("hello  world".to_owned(), 6));
    assert_eq!(inner.chat_input.kill_buffer, "big");
    // `aw` takes the blanks after the word.
    assert_edit("hello big world", 7, "daw", ("hello world", 6));
    assert_edit("hello big world", 7, "ciwX⎋", ("hello X world", 6));
    // With no blanks after, `aw` takes the blanks before, but never the indent.
    assert_edit("hello world", 6, "daw", ("hello", 4));
    assert_edit("  one two", 3, "daw", ("  two", 2));
    // `W` joins punctuation into the word, `w` splits on it.
    assert_edit("foo.bar(baz)", 4, "diW", ("", 0));
    assert_edit("foo.bar(baz)", 0, "diw", (".bar(baz)", 0));
}

#[test]
fn word_objects_on_an_empty_line() {
    // `iw` on an empty line takes nothing; `aw` reaches the next word across the line break.
    assert_edit("a\n\nb", 2, "diw", ("a\n\nb", 2));
    let mut around = app(Mode::Normal, "a\n\nb", 2);
    assert_eq!(type_keys(&mut around, "daw"), ("a".to_owned(), 0));
    assert_eq!(around.chat_input.kill_buffer, "\nb");
}

#[test]
fn an_unknown_object_cancels_the_operator() {
    assert_edit("hello big world", 7, "dix", ("hello big world", 7));
    let mut a = app(Mode::Normal, "hello", 0);
    type_keys(&mut a, "di⎋");
    assert_eq!(a.vim.pending, None);
}

#[test]
fn visual_word_objects_select_then_extend() {
    // The `viwd` that left "hello orld" before word objects existed.
    let mut select = app(Mode::Normal, "hello big world", 6);
    type_keys(&mut select, "viw");
    assert_eq!(vibe_rs::vim::selection(&select), Some((6, 9)));
    assert_eq!(type_keys(&mut select, "d"), ("hello  world".to_owned(), 6));
    // Each further object grows the selection by one.
    assert_edit("hello big world", 0, "vawawd", ("world", 0));
    // Extending backward from the cursor.
    assert_edit("one two", 4, "vbiwd", ("wo", 0));
}

#[test]
fn a_word_object_turns_a_linewise_selection_characterwise() {
    let mut a = app(Mode::Normal, "one two\nthree", 0);
    type_keys(&mut a, "Viw");
    assert_eq!(
        a.vim.mode,
        Mode::Visual {
            kind: VisualKind::Char,
            anchor: 0,
        }
    );
    assert_eq!(type_keys(&mut a, "d"), (" two\nthree".to_owned(), 0));
}
