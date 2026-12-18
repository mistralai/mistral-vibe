//! Vim text objects after `d`, `c` and `y`, and in Visual mode: words (`iw`, `aW`, ...), blocks (`i(`, `a{`, `ib`,
//! ...), quotes (`i"`, `a'`, ...) and paragraphs (`ip`, `ap`).

use vibe_rs::vim::{Mode, VisualKind};

use crate::vim::{app, assert_edit, run, type_keys};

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

#[test]
fn block_objects_take_what_the_brackets_hold() {
    assert_edit("f(a, b) x", 3, "di(", ("f() x", 2));
    assert_edit("f(a, b) x", 3, "da(", ("f x", 1));
    // `b` names `(`, and the caret may sit on either bracket.
    assert_edit("f(a, b) x", 6, "dib", ("f() x", 2));
    assert_edit("f(a, b) x", 1, "di)", ("f() x", 2));
    // A count reaches an outer block.
    assert_edit("f(a, (b), c)", 6, "di(", ("f(a, (), c)", 6));
    assert_edit("f(a, (b), c)", 6, "2di(", ("f()", 2));
    // Before any bracket, the object takes the next block on the line.
    let mut yank = app(Mode::Normal, "x = [1, 2]", 0);
    assert_eq!(type_keys(&mut yank, "yi["), ("x = [1, 2]".to_owned(), 5));
    assert_eq!(yank.chat_input.kill_buffer, "1, 2");
    // An escaped bracket does not close the block.
    assert_edit("(a\\)b)", 1, "di(", ("()", 1));
    assert_edit("a<b>c", 2, "di<", ("a<>c", 2));
    // An empty block takes nothing and leaves the caret inside.
    assert_edit("    y()", 5, "di(", ("    y()", 6));
}

#[test]
fn brackets_in_strings_and_character_literals_do_not_close_a_block() {
    assert_edit("(a \"(\" b)", 1, "di(", ("()", 1));
    assert_edit("(a ')' b)", 1, "di(", ("()", 1));
    // The opening bracket is found blind to quotes, then its match is not, as in Vim.
    assert_edit("print(\"(\" + s)", 12, "di(", ("print(\"(\" + s)", 12));
    assert_edit("f(\"(\", x)", 1, "vi(d", ("f()", 2));
    for (text, cursor, keys, want) in [
        // With an odd number of double quotes on the line, they delimit nothing.
        ("(a \" ( b)", 1, "di(", ("(a \" ( b)", 1)),
        ("(a \" ) b)", 1, "di(", ("() b)", 1)),
        // An escaped quote, or one in a `'"'` literal, opens no string.
        ("f(\") \\\")", 2, "di(", ("f() \\\")", 2)),
        ("f(\"\\\")\")", 2, "di(", ("f()", 2)),
        ("f('\"', \")\")", 2, "di(", ("f()", 2)),
        ("f('\\'', \")\")", 2, "di(", ("f()", 2)),
        // From inside a string, Vim still counts quotes from the line start.
        ("f(\"a (b) c\")", 5, "di(", ("f(\"a () c\")", 6)),
        ("f(\"a (b c\")", 6, "di(", ("f(\"a (b c\")", 6)),
        ("x = \"(\" + f(\")\")", 13, "di(", ("x = \"(\" + f()", 12)),
        // A trailing backslash continues a string on the next line.
        ("f(\"a\\\n(b\") x)", 2, "di(", ("f() x)", 2)),
        ("f(\"a\\\n)b\" x)", 2, "di(", ("f()", 2)),
        ("(x\\\n\")\" y)", 1, "di(", ("()", 1)),
        // A Visual selection grows past strings to the block around it.
        ("f(a, \")\", (b))", 11, "vi(i(d", ("f(a, \")\", ())", 11)),
        ("g(\")\", f(x))", 9, "va(a(d", ("g(\")\", f)", 8)),
    ] {
        assert_eq!(
            run(text, cursor, keys),
            (want.0.to_owned(), want.1),
            "{keys} on {text:?}"
        );
    }
    // A closing bracket in a string on the next line is skipped too.
    let mut yank = app(Mode::Normal, "(a \"(\" b)\nx = ')' + f(y)", 0);
    type_keys(&mut yank, "yi)");
    assert_eq!(yank.chat_input.kill_buffer, "a \"(\" b");
}

#[test]
fn objects_on_multibyte_text() {
    assert_edit("g(\"é(\", ü)", 1, "di(", ("g()", 2));
    assert_edit("日本(語) x", 0, "di(", ("日本() x", 7));
    assert_edit("日本(語) x", 0, "va(d", ("日本 x", 6));
    assert_edit("é(ü) \"ñ\"", 0, "vi\"i\"d", ("é(ü) \"\"", 8));
}

#[test]
fn a_block_over_whole_lines_is_taken_linewise() {
    let mut delete = app(Mode::Normal, "f {\n    a\n}", 8);
    assert_eq!(type_keys(&mut delete, "di{"), ("f {\n}".to_owned(), 4));
    assert_eq!(delete.chat_input.kill_buffer, "    a");
    assert_eq!(
        type_keys(&mut delete, "p"),
        ("f {\n}\n    a".to_owned(), 10)
    );
    // Undoing a linewise change puts the caret back on the block's first line.
    assert_edit(
        "f {\n    a\n    b\n}",
        15,
        "ci{Z⎋u",
        ("f {\n    a\n    b\n}", 10),
    );
}

#[test]
fn quote_objects_take_the_quoted_text_on_the_caret_line() {
    let text = "say \"hi there\" now";
    assert_edit(text, 6, "di\"", ("say \"\" now", 5));
    // `a\"` takes the blanks after the closing quote.
    assert_edit(text, 6, "da\"", ("say now", 4));
    // The caret may sit on either quote, or before the string.
    assert_edit(text, 13, "di\"", ("say \"\" now", 5));
    assert_edit(text, 0, "di\"", ("say \"\" now", 5));
    // A count takes the quotes but not the blanks.
    assert_edit(text, 6, "d2i\"", ("say  now", 4));
    // An escaped quote does not end the string.
    assert_edit("x \"a\\\"b\" y", 3, "di\"", ("x \"\" y", 3));
    assert_edit("it's 'q' here", 6, "ci'Z⎋", ("it's 'Z' here", 6));
    assert_edit("`cmd` ok", 0, "di`", ("`` ok", 1));
}

#[test]
fn paragraph_objects_take_whole_lines() {
    let text = "one\ntwo\n\nthree\nfour\n\n\nfive";
    assert_edit(text, 10, "dip", ("one\ntwo\n\n\n\nfive", 9));
    // `ap` takes the blank lines after the paragraph, or before it at the end.
    assert_edit(text, 10, "dap", ("one\ntwo\n\nfive", 9));
    assert_edit(text, 23, "dap", ("one\ntwo\n\nthree\nfour", 15));
    // On blank lines, `ip` takes the blank lines.
    assert_edit(text, 20, "dip", ("one\ntwo\n\nthree\nfour\nfive", 20));
    let mut yank = app(Mode::Normal, text, 17);
    assert_eq!(type_keys(&mut yank, "yip").1, 9);
    assert_eq!(yank.chat_input.kill_buffer, "three\nfour");
}

#[test]
fn visual_block_and_quote_objects_grow_outward() {
    let mut block = app(Mode::Normal, "f(a, (bc), d)", 6);
    type_keys(&mut block, "vi(");
    assert_eq!(vibe_rs::vim::selection(&block), Some((6, 8)));
    // Once the inside is selected, `i(` reaches the outer block, then `a(` takes its brackets.
    type_keys(&mut block, "i(");
    assert_eq!(vibe_rs::vim::selection(&block), Some((2, 12)));
    type_keys(&mut block, "a(");
    assert_eq!(vibe_rs::vim::selection(&block), Some((1, 13)));
    let mut quote = app(Mode::Normal, "say \"hi there\" now", 6);
    type_keys(&mut quote, "vi\"");
    assert_eq!(vibe_rs::vim::selection(&quote), Some((5, 13)));
    type_keys(&mut quote, "i\"");
    assert_eq!(vibe_rs::vim::selection(&quote), Some((4, 14)));
}

#[test]
fn visual_paragraph_objects_select_lines_and_extend() {
    let text = "one\ntwo\n\nthree\nfour\n\n\nfive";
    for (keys, want) in [
        ("vipy", "three\nfour"),
        ("vipipy", "three\nfour\n\n"),
        ("Vipipy", "three\nfour\n\n"),
        ("vipipipy", "three\nfour\n\n\nfive"),
    ] {
        let mut visual = app(Mode::Normal, text, 10);
        assert_eq!(type_keys(&mut visual, keys).1, 9, "{keys}");
        assert_eq!(visual.chat_input.kill_buffer, want, "{keys}");
    }
    let mut kind = app(Mode::Normal, text, 10);
    type_keys(&mut kind, "vip");
    assert!(matches!(
        kind.vim.mode,
        Mode::Visual {
            kind: VisualKind::Line,
            ..
        }
    ));
}
