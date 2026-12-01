//! Composer keymap behavior on the question app's focused free-text row.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use vibe_rs::app::App;
use vibe_rs::question_app::other_option_idx;
use vibe_rs::question_input::handle_key;

use crate::support::{ctrl, press_question as press, stub, with_question};

fn focused_other(mut app: App) -> App {
    app.question_app
        .list
        .highlight(other_option_idx(&app).unwrap());
    app
}

fn send(app: &mut App, code: KeyCode, modifiers: KeyModifiers) {
    handle_key(app, &stub(), KeyEvent::new(code, modifiers));
}

fn press_ctrl(app: &mut App, ch: char) {
    handle_key(app, &stub(), ctrl(ch));
}

fn type_text(app: &mut App, text: &str) {
    for ch in text.chars() {
        press(app, KeyCode::Char(ch));
    }
}

fn other(app: &App) -> &str {
    app.question_app
        .other_texts
        .get(&0)
        .map_or("", |text| text.as_str())
}

fn cursor(app: &App) -> usize {
    app.question_app.other_cursor
}

#[test]
fn ctrl_a_and_ctrl_e_move_the_caret_to_the_line_ends() {
    let mut app = focused_other(with_question(false));
    type_text(&mut app, "hello world");

    press_ctrl(&mut app, 'a');
    assert_eq!(cursor(&app), 0);

    press_ctrl(&mut app, 'e');
    assert_eq!(cursor(&app), "hello world".len());
    assert_eq!(other(&app), "hello world");
}

#[test]
fn line_and_word_deletes_behave_like_the_composer() {
    let ctrl_delete = KeyEvent::new(KeyCode::Delete, KeyModifiers::CONTROL);
    for (case, keys, text, caret) in [
        ("ctrl+u to the line start", vec![ctrl('u')], "", 0),
        ("ctrl+k to the line end", vec![ctrl('a'), ctrl('k')], "", 0),
        ("ctrl+w the word left", vec![ctrl('w')], "hello ", 6),
        (
            "ctrl+delete the word right",
            vec![ctrl('a'), ctrl_delete],
            " world",
            0,
        ),
    ] {
        let mut app = focused_other(with_question(false));
        type_text(&mut app, "hello world");

        for key in keys {
            handle_key(&mut app, &stub(), key);
        }

        assert_eq!(other(&app), text, "{case}");
        assert_eq!(cursor(&app), caret, "{case}");
    }
}

#[test]
fn home_end_and_delete_behave_like_the_composer() {
    let mut app = focused_other(with_question(false));
    type_text(&mut app, "hello");

    press(&mut app, KeyCode::Home);
    assert_eq!(cursor(&app), 0);

    press(&mut app, KeyCode::Delete);
    assert_eq!(other(&app), "ello");
    assert_eq!(cursor(&app), 0);

    press(&mut app, KeyCode::End);
    assert_eq!(cursor(&app), "ello".len());
}

#[test]
fn alt_b_and_alt_f_move_the_caret_by_words() {
    let mut app = focused_other(with_question(false));
    type_text(&mut app, "hello world");

    send(&mut app, KeyCode::Char('b'), KeyModifiers::ALT);
    assert_eq!(cursor(&app), 6);

    send(&mut app, KeyCode::Char('f'), KeyModifiers::ALT);
    assert_eq!(cursor(&app), "hello world".len());
}

#[test]
fn typing_and_backspace_retick_the_free_text_row_in_multi_select() {
    let other_idx = other_option_idx(&with_question(true)).unwrap();
    let mut app = focused_other(with_question(true));

    type_text(&mut app, "x");
    assert!(app.question_app.multi_selections[&0].contains(&other_idx));

    press(&mut app, KeyCode::Backspace);
    assert!(!app.question_app.multi_selections[&0].contains(&other_idx));
}

#[test]
fn up_and_down_still_move_rows_while_the_row_is_focused() {
    let mut app = focused_other(with_question(false));

    press(&mut app, KeyCode::Up);
    assert_eq!(app.question_app.list.selected(), 1);

    press(&mut app, KeyCode::Down);
    assert_eq!(
        app.question_app.list.selected(),
        other_option_idx(&app).unwrap()
    );
}

#[test]
fn esc_still_cancels_while_the_row_is_focused() {
    let mut app = focused_other(with_question(false));
    app.question_app.open = true;

    press(&mut app, KeyCode::Esc);

    assert!(!app.question_app.open);
}

#[test]
fn number_keys_do_not_jump_rows_while_the_row_is_focused() {
    let mut app = focused_other(with_question(false));

    press(&mut app, KeyCode::Char('1'));

    assert_eq!(
        app.question_app.list.selected(),
        other_option_idx(&app).unwrap()
    );
    assert_eq!(other(&app), "1");
}

#[test]
fn ctrl_j_and_shift_enter_insert_newlines_without_submitting() {
    let mut app = focused_other(with_question(false));
    app.question_app.open = true;

    press_ctrl(&mut app, 'j');
    send(&mut app, KeyCode::Enter, KeyModifiers::SHIFT);

    assert_eq!(other(&app), "\n\n");
    assert!(app.question_app.open);
}

#[test]
fn modified_enters_do_not_submit_the_focused_row() {
    for (case, modifiers, text) in [
        ("ctrl+enter", KeyModifiers::CONTROL, "draft"),
        ("alt+enter inserts a newline", KeyModifiers::ALT, "draft\n"),
    ] {
        let mut app = focused_other(with_question(false));
        app.question_app.open = true;
        type_text(&mut app, "draft");

        send(&mut app, KeyCode::Enter, modifiers);

        assert_eq!(other(&app), text, "{case}");
        assert!(app.question_app.answers.is_empty(), "{case}");
        assert!(app.question_app.open, "{case}");
    }
}

#[test]
fn enter_and_shift_enter_still_select_on_an_option_row() {
    let mut app = with_question(false);
    let mut second = with_question(false);
    second.question_app.list.highlight(1);

    press(&mut app, KeyCode::Enter);
    send(&mut second, KeyCode::Enter, KeyModifiers::SHIFT);

    assert_eq!(
        app.question_app.answers.get(&0),
        Some(&("Alpha".into(), false))
    );
    assert_eq!(
        second.question_app.answers.get(&0),
        Some(&("Beta".into(), false))
    );
}

#[test]
fn enter_on_the_focused_row_toggles_it_in_multi_select() {
    let other_idx = other_option_idx(&with_question(true)).unwrap();
    let mut app = focused_other(with_question(true));
    app.question_app.open = true;

    press(&mut app, KeyCode::Enter);
    assert!(app.question_app.multi_selections[&0].contains(&other_idx));

    press(&mut app, KeyCode::Enter);
    assert!(!app.question_app.multi_selections[&0].contains(&other_idx));

    assert!(app.question_app.open);
}

#[test]
fn a_no_op_edit_keeps_the_tick_on_an_empty_ticked_row() {
    let other_idx = other_option_idx(&with_question(true)).unwrap();
    let mut app = focused_other(with_question(true));
    app.question_app
        .multi_selections
        .entry(0)
        .or_default()
        .insert(other_idx);

    press(&mut app, KeyCode::Backspace);

    assert!(app.question_app.multi_selections[&0].contains(&other_idx));
}

#[test]
fn caret_moves_do_not_create_an_entry_for_untyped_text() {
    let mut app = focused_other(with_question(false));

    press(&mut app, KeyCode::Left);
    press(&mut app, KeyCode::Home);

    assert!(!app.question_app.other_texts.contains_key(&0));
}
