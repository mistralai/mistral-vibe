//! Vim Visual modes (`v` characterwise and `V` linewise): selection, motions, and operators.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use vibe_rs::sessions_page::left_opens_now;
use vibe_rs::vim::{caret, selection, takes_esc, Mode, VisualKind};

use crate::support::{ctrl, key, send_key};
use crate::vim::{app, assert_edit, type_keys};

#[test]
fn visual_entry_toggle_switch_and_escape() {
    let mut a = app(Mode::Normal, "hello world", 1);
    type_keys(&mut a, "v");
    assert_eq!(
        a.vim.mode,
        Mode::Visual {
            kind: VisualKind::Char,
            anchor: 1,
        }
    );
    assert_eq!(selection(&a), Some((1, 2)));
    assert!(takes_esc(&a));

    // `V` switches from characterwise to linewise keeping the anchor.
    type_keys(&mut a, "V");
    assert_eq!(
        a.vim.mode,
        Mode::Visual {
            kind: VisualKind::Line,
            anchor: 1,
        }
    );
    assert_eq!(selection(&a), Some((0, 11)));

    // Pressing `V` again leaves Visual Line back to Normal.
    type_keys(&mut a, "V");
    assert_eq!(a.vim.mode, Mode::Normal);
    assert_eq!(selection(&a), None);

    // Pressing `v` then `v` toggles back to Normal; `v` then `Esc` also leaves Visual.
    type_keys(&mut a, "vv");
    assert_eq!(a.vim.mode, Mode::Normal);
    type_keys(&mut a, "vll⎋");
    assert_eq!(a.vim.mode, Mode::Normal);
    assert_eq!(caret(&a), 3);
    assert_eq!(selection(&a), None);
}

#[test]
fn visual_char_motions_and_operators() {
    // Forward selection with `e`, delete with `d` and `x`.
    assert_edit("hello world", 0, "ved", (" world", 0));
    assert_edit("hello world", 0, "vex", (" world", 0));
    // Backward selection from end of word to start.
    assert_edit("hello world", 4, "vbd", (" world", 0));
    // Single-character selection (`v` without moving).
    assert_edit("abc", 1, "vd", ("ac", 1));
    // `o` swaps anchor and cursor so the other end extends (`c` -> `cd` -> `bcd`).
    assert_edit("abcdef", 2, "vlohd", ("aef", 1));
    // `c` and `s` delete the selection and enter Insert mode; undo reverts both together.
    let mut a = app(Mode::Normal, "hello world", 0);
    assert_eq!(type_keys(&mut a, "vecHI⎋"), ("HI world".to_owned(), 1));
    assert_eq!(type_keys(&mut a, "u"), ("hello world".to_owned(), 0));
    assert_edit("hello world", 6, "v$s!", ("hello !", 7));
    // Multibyte / grapheme selection includes the full cluster.
    assert_edit("aé😀b", 1, "vld", ("ab", 1));
}

#[test]
fn entering_visual_keeps_the_column_j_and_k_aim_at() {
    for (text, keys, want) in [
        ("abc\nabcdef", "$vj⎋", 9),
        ("\nabcdef", "$Vj⎋", 6),
        ("abcdefgh\nab\nabcdefgh", "$jvj⎋", 19),
        // On the first or last line, `k` and `j` fail and leave the caret.
        ("hello big world", "wvj⎋", 6),
        ("hello big world", "wvk⎋", 6),
    ] {
        let mut a = app(Mode::Normal, text, 0);
        a.view.input_area.width = 40;
        assert_eq!(type_keys(&mut a, keys).1, want, "{keys} on {text:?}");
    }
    // `Up` and `Down`, and `Ctrl+P` and `Ctrl+N`, fail at the edges too, so the selection keeps its one character.
    for (cursor, arrow, want) in [
        (1, key(KeyCode::Up), "ac\nabc"),
        (5, key(KeyCode::Down), "abc\nac"),
        (1, ctrl('p'), "ac\nabc"),
        (5, ctrl('n'), "abc\nac"),
    ] {
        let mut a = app(Mode::Normal, "abc\nabc", cursor);
        a.view.input_area.width = 40;
        type_keys(&mut a, "v");
        send_key(&mut a, arrow);
        assert_eq!(type_keys(&mut a, "d").0, want, "{arrow:?}");
    }
}

#[test]
fn visual_line_motions_and_operators() {
    // Single-line `Vd` deletes the line and its newline, landing on the next first non-blank.
    assert_edit("one\n  two\nthree", 1, "Vd", ("  two\nthree", 2));
    // Multi-line `Vjd` deletes both lines.
    let mut multi = app(Mode::Normal, "one\ntwo\nthree", 0);
    multi.view.input_area.width = 40;
    assert_eq!(type_keys(&mut multi, "Vjd"), ("three".to_owned(), 0));
    // Deleting the last line strips the preceding newline.
    assert_edit("one\ntwo", 5, "Vd", ("one", 0));
    // `Vggd` extends to the first line.
    assert_edit("one\ntwo\nthree", 9, "Vggd", ("", 0));
    // `Vc` and `Vs` clear the selected lines while keeping one empty line in Insert mode.
    let mut a = app(Mode::Normal, "one\ntwo\nthree", 5);
    assert_eq!(
        type_keys(&mut a, "VcNEW⎋"),
        ("one\nNEW\nthree".to_owned(), 6)
    );
    assert_eq!(type_keys(&mut a, "u"), ("one\ntwo\nthree".to_owned(), 4));
}

#[test]
fn visual_yank_populates_kill_buffer_and_moves_caret_to_start() {
    let mut a = app(Mode::Normal, "hello world", 6);
    type_keys(&mut a, "v$y");
    assert_eq!(a.vim.mode, Mode::Normal);
    assert_eq!(a.chat_input.kill_buffer, "world");
    assert_eq!(caret(&a), 6);

    // Linewise yank copies the full selected lines.
    let mut b = app(Mode::Normal, "one\ntwo\nthree", 5);
    b.view.input_area.width = 40;
    type_keys(&mut b, "Vjy");
    assert_eq!(b.vim.mode, Mode::Normal);
    assert_eq!(b.chat_input.kill_buffer, "two\nthree");
    assert_eq!(caret(&b), 4);

    // Yanking on an empty buffer leaves kill_buffer empty and exits Visual.
    let mut empty = app(Mode::Normal, "", 0);
    type_keys(&mut empty, "vy");
    assert_eq!(empty.vim.mode, Mode::Normal);
    assert_eq!(empty.chat_input.kill_buffer, "");
}

#[test]
fn visual_selection_reaches_line_breaks_and_replaces_characters() {
    // `v$` selects the line break too, so `d` joins the lines.
    let mut join = app(Mode::Normal, "ab\ncd", 0);
    assert_eq!(type_keys(&mut join, "v$d"), ("cd".to_owned(), 0));
    assert_eq!(join.chat_input.kill_buffer, "ab\n");
    // On an empty line the selection is its line break.
    assert_edit("a\n\nb", 2, "vd", ("a\nb", 2));
    // `r` replaces every selected character and returns to Normal mode.
    let mut replace = app(Mode::Normal, "abc", 0);
    assert_eq!(type_keys(&mut replace, "vlrQ"), ("QQc".to_owned(), 0));
    assert_eq!(replace.vim.mode, Mode::Normal);
    // Delete removes the whole selection, like `d`.
    let mut delete = app(Mode::Normal, "abc", 0);
    type_keys(&mut delete, "vl");
    send_key(&mut delete, key(KeyCode::Delete));
    assert_eq!(delete.chat_input.input, "c");
    assert_eq!(delete.chat_input.kill_buffer, "ab");
}

#[test]
fn visual_guards_enter_empty_buffer_and_sessions_left() {
    // Empty buffer never panics on Visual commands or Left.
    let mut empty = app(Mode::Normal, "", 0);
    type_keys(&mut empty, "v");
    assert_eq!(selection(&empty), None);
    assert!(!left_opens_now(&empty));
    type_keys(&mut empty, "d");
    assert_eq!(empty.vim.mode, Mode::Normal);

    // Enter in Visual mode does not submit the prompt.
    let mut a = app(Mode::Normal, "keep me", 0);
    type_keys(&mut a, "vl⏎");
    assert_eq!(a.chat_input.input, "keep me");
    assert!(matches!(a.vim.mode, Mode::Visual { .. }));

    // Modified Enter (e.g. Ctrl+Enter) does not submit in Visual mode either.
    send_key(&mut a, KeyEvent::new(KeyCode::Enter, KeyModifiers::CONTROL));
    assert_eq!(a.chat_input.input, "keep me");
    assert!(matches!(a.vim.mode, Mode::Visual { .. }));

    // Arrow keys and composer shortcuts (e.g. Ctrl+E) work in Visual mode like Normal mode.
    send_key(&mut a, key(KeyCode::Right));
    assert!(matches!(a.vim.mode, Mode::Visual { .. }));
    assert_eq!(selection(&a), Some((0, 3)));
    send_key(
        &mut a,
        KeyEvent::new(KeyCode::Char('e'), KeyModifiers::CONTROL),
    );
    assert!(matches!(a.vim.mode, Mode::Visual { .. }));
    assert_eq!(selection(&a), Some((0, 7)));

    // Ctrl+R in Visual mode redoes instead of opening reverse search.
    let mut r = app(Mode::Normal, "hello world", 0);
    type_keys(&mut r, "dwuv");
    send_key(
        &mut r,
        KeyEvent::new(KeyCode::Char('r'), KeyModifiers::CONTROL),
    );
    assert!(r.reverse_search.is_none());
    assert_eq!(r.vim.mode, Mode::Normal);
    assert_eq!(r.chat_input.input, "world");

    // Destructive composer shortcuts (e.g. Ctrl+K, Ctrl+D) exit Visual mode instead of leaving a stale anchor.
    let mut k = app(Mode::Normal, "hello world", 0);
    type_keys(&mut k, "vll");
    send_key(
        &mut k,
        KeyEvent::new(KeyCode::Char('k'), KeyModifiers::CONTROL),
    );
    assert_eq!(k.vim.mode, Mode::Normal);
    assert_eq!(k.chat_input.input, "he");

    let mut d = app(Mode::Normal, "abcde", 0);
    type_keys(&mut d, "vll");
    send_key(
        &mut d,
        KeyEvent::new(KeyCode::Char('d'), KeyModifiers::CONTROL),
    );
    assert_eq!(d.vim.mode, Mode::Normal);
    assert_eq!(d.chat_input.input, "abde");

    // Bracketed paste replaces the Visual selection and exits Visual mode.
    let mut p = app(Mode::Normal, "hello world", 6);
    type_keys(&mut p, "v$");
    vibe_rs::input::handle_paste(&mut p, "vibe".into());
    assert_eq!(p.vim.mode, Mode::Normal);
    assert_eq!(p.chat_input.input, "hello vibe");

    // Visual `j`/`k` never recall prompt history at the top or bottom of a draft.
    let mut h = app(Mode::Normal, "current draft", 0);
    h.view.input_area.width = 40;
    h.chat_input.history.add("older prompt");
    type_keys(&mut h, "vkj");
    assert_eq!(h.chat_input.input, "current draft");
    assert!(matches!(h.vim.mode, Mode::Visual { .. }));

    // A composer mouse press exits Visual mode instead of keeping a stale anchor.
    let mut m = app(Mode::Normal, "hello world", 0);
    m.view.input_area = ratatui::layout::Rect::new(0, 0, 40, 3);
    type_keys(&mut m, "vl");
    assert!(matches!(m.vim.mode, Mode::Visual { .. }));
    vibe_rs::selection::press(&mut m, (8, 1));
    assert_eq!(m.vim.mode, Mode::Normal);
    assert_eq!(selection(&m), None);

    // Shift+Arrow in Visual mode exits Visual so native and Visual selections never coexist.
    let mut s = app(Mode::Normal, "hello world", 0);
    type_keys(&mut s, "vl");
    send_key(&mut s, KeyEvent::new(KeyCode::Right, KeyModifiers::SHIFT));
    assert_eq!(s.vim.mode, Mode::Normal);
    assert!(s.chat_input.anchor.is_some());

    // Entering Visual (`v`/`V`) clears any pre-existing native selection anchor.
    let mut e = app(Mode::Normal, "hello world", 2);
    e.chat_input.anchor = Some(0);
    type_keys(&mut e, "v");
    assert!(matches!(e.vim.mode, Mode::Visual { .. }));
    assert_eq!(e.chat_input.anchor, None);

    // Any external draft mutation through `completion_manager::input_changed` exits Visual mode.
    let mut ext = app(Mode::Normal, "hello world", 0);
    type_keys(&mut ext, "vl");
    ext.chat_input.input = "replaced".into();
    vibe_rs::completion_manager::input_changed(&mut ext);
    assert_eq!(ext.vim.mode, Mode::Normal);

    // Charwise Visual on a blank line selects its newline so `vd` removes the blank line.
    let mut blank = app(Mode::Normal, "a\n\nb", 2);
    type_keys(&mut blank, "vd");
    assert_eq!(blank.chat_input.input, "a\nb");
    assert_eq!(blank.vim.mode, Mode::Normal);
}

#[test]
fn completion_popup_only_opens_in_insert_mode() {
    let mut a = app(Mode::Insert, "he", 2);
    a.chat_input.mode = vibe_rs::input_modes::InputMode::Slash;
    vibe_rs::completion_manager::input_changed(&mut a);
    assert!(
        !a.completion.entries.is_empty(),
        "Insert mode should populate slash completions"
    );

    // Normal mode must not open or keep completion entries on draft changes (e.g. `u` undo).
    a.vim.mode = Mode::Normal;
    vibe_rs::completion_manager::input_changed(&mut a);
    assert!(
        a.completion.entries.is_empty(),
        "Normal mode should suppress completion popups"
    );

    // Visual mode also suppresses completions.
    type_keys(&mut a, "v");
    vibe_rs::completion_manager::refresh(&mut a);
    assert!(a.completion.entries.is_empty());
}
