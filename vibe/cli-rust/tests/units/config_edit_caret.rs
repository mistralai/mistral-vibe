//! `/config` text box: caret jumps drop the selection and end the undo step, and a cramped box takes clicks.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use ratatui::layout::Rect;
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::selection::Granularity;
use vibe_rs::{config, config_edit, config_fields};

fn editing(value: &str) -> App {
    let mut app = App::default();
    app.config_screen.open = true;
    let loaded = config_fields::parse(&json!({"fields": [
        {"name": "note", "path": "/note", "kind": "str", "value": value}
    ]}));
    config::apply_loaded(&mut app, loaded);
    let field = app.config_screen.fields[0].clone();
    config_edit::open(&mut app, field);
    app
}

fn send(app: &mut App, code: KeyCode, modifiers: KeyModifiers) {
    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    let (tx, _rx) = tokio::sync::mpsc::channel(1);
    config_edit::handle_key(app, &client, &tx, KeyEvent::new(code, modifiers));
}

fn draft(app: &App) -> &str {
    &app.config_screen.edit.as_ref().unwrap().draft
}

#[test]
fn ctrl_home_drops_the_selection_and_ends_the_undo_step() {
    let mut app = editing("ab");
    send(&mut app, KeyCode::Char('c'), KeyModifiers::NONE);
    send(&mut app, KeyCode::Home, KeyModifiers::CONTROL);
    send(&mut app, KeyCode::Char('z'), KeyModifiers::NONE);
    assert_eq!(draft(&app), "zabc");
    send(&mut app, KeyCode::Char('z'), KeyModifiers::SUPER);
    assert_eq!(draft(&app), "abc", "the jump ended the typed word's step");

    let edit = app.config_screen.edit.as_mut().unwrap();
    edit.anchor = Some(0);
    send(&mut app, KeyCode::End, KeyModifiers::CONTROL);
    let edit = app.config_screen.edit.as_ref().unwrap();
    assert_eq!((edit.cursor, edit.anchor), (3, None));
}

#[test]
fn a_click_in_a_box_squeezed_to_no_rows_does_not_panic() {
    let mut app = editing("ab");
    app.config_screen.edit.as_mut().unwrap().text_area = Rect::new(4, 5, 20, 0);
    config_edit::press(&mut app, (6, 5));
    assert_eq!(app.config_screen.edit.as_ref().unwrap().anchor, None);
}

fn editing_lines() -> App {
    let mut app = App::default();
    app.config_screen.open = true;
    let lines: Vec<String> = (0..30).map(|index| format!("line{index:02}")).collect();
    let loaded = config_fields::parse(&json!({"fields": [
        {"name": "note", "path": "/note", "kind": "list", "value": lines}
    ]}));
    config::apply_loaded(&mut app, loaded);
    let field = app.config_screen.fields[0].clone();
    config_edit::open(&mut app, field);
    app
}

#[test]
fn a_double_click_selects_the_word_without_touching_the_global_chain() {
    let mut app = editing("alpha delta");
    app.config_screen.edit.as_mut().unwrap().text_area = Rect::new(4, 5, 20, 3);
    let at = (6, 5);
    config_edit::press(&mut app, at);
    config_edit::press(&mut app, at);
    let edit = app.config_screen.edit.as_ref().unwrap();
    assert_eq!(
        (edit.cursor, edit.anchor),
        (5, Some(0)),
        "the word is selected"
    );
    assert_eq!(
        app.selection.granularity,
        Granularity::Char,
        "the box keeps its click chain to itself"
    );
}

#[test]
fn a_press_on_the_box_border_places_no_caret() {
    let mut app = editing("alpha delta");
    app.config_screen.edit.as_mut().unwrap().text_area = Rect::new(4, 5, 20, 3);
    let cursor = app.config_screen.edit.as_ref().unwrap().cursor;
    for at in [(6, 4), (6, 8), (3, 6), (24, 6)] {
        config_edit::press(&mut app, at);
        let edit = app.config_screen.edit.as_ref().unwrap();
        assert_eq!(
            edit.cursor, cursor,
            "a border press moves no caret at {at:?}"
        );
        assert_eq!(edit.anchor, None);
        assert_eq!(edit.press, None);
    }
}

#[test]
fn a_drag_past_the_box_border_stops_at_the_painted_window() {
    let mut app = editing_lines();
    {
        let edit = app.config_screen.edit.as_mut().unwrap();
        edit.text_area = Rect::new(4, 5, 20, 3);
        edit.scroll = 10;
        edit.cursor = 0;
    }
    config_edit::drag(&mut app, (6, 7));
    let inside = app.config_screen.edit.as_ref().unwrap().cursor;
    config_edit::drag(&mut app, (6, 60));
    let below = app.config_screen.edit.as_ref().unwrap().cursor;
    assert_eq!(inside, 86, "row 12, column 2 of the draft");
    assert_eq!(
        below, inside,
        "a drag below the box clamps to its last painted row"
    );
}

#[test]
fn a_wheel_notch_scrolls_a_text_box_two_lines() {
    let mut app = editing_lines();
    app.config_screen.edit.as_mut().unwrap().scroll = 10;
    config_edit::wheel(&mut app, 1);
    assert_eq!(app.config_screen.edit.as_ref().unwrap().scroll, 12);
    config_edit::wheel(&mut app, -1);
    assert_eq!(app.config_screen.edit.as_ref().unwrap().scroll, 10);
}

#[test]
fn a_wheel_notch_scrolls_a_locked_value_two_lines() {
    let mut app = editing_lines();
    {
        let edit = app.config_screen.edit.as_mut().unwrap();
        edit.field.writable = false;
        edit.scroll = 10;
    }
    config_edit::wheel(&mut app, 1);
    assert_eq!(app.config_screen.edit.as_ref().unwrap().scroll, 12);
}
