//! Config editor state keeps one authoritative value and invalidates stale geometry.

use crossterm::event::{MouseButton, MouseEventKind};
use ratatui::backend::TestBackend;
use ratatui::Terminal;
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::config::{self, ConfigField};
use vibe_rs::mouse::{self, MouseTarget};
use vibe_rs::ui;
use vibe_rs::{config_edit, config_fields};

fn enum_field(value: &str) -> ConfigField {
    ConfigField {
        name: "mode".into(),
        label: String::new(),
        group: String::new(),
        shadowed_by: Default::default(),
        popular: true,
        path: "/mode".into(),
        raw_value: json!(value),
        kind: "enum".into(),
        writable: true,
        overridden: false,
        enum_choices: vec!["first".into(), "second".into()],
        description: String::new(),
        value_labels: Default::default(),
        layers: vec![],
    }
}

#[test]
fn unknown_choice_uses_the_highlighted_fallback_value() {
    let mut app = App::default();

    config_edit::open(&mut app, enum_field("removed"));

    let edit = app.config_screen.edit.as_ref().unwrap();
    assert_eq!(edit.draft, "first");
    assert_eq!(edit.cursor, edit.draft.len());
}

#[test]
fn resize_invalidates_editor_geometry() {
    let mut app = App::default();
    config_edit::open(&mut app, enum_field("first"));
    app.config_screen.edit.as_mut().unwrap().input_width = Some(42);

    config_edit::resized(&mut app);

    assert_eq!(app.config_screen.edit.unwrap().input_width, None);
}

#[test]
fn opening_a_setting_preselects_the_layer_holding_its_value() {
    let mut app = App::default();
    app.config_screen.targets = vec![
        "user-toml".into(),
        "project-toml".into(),
        "overrides".into(),
    ];
    let mut field = enum_field("first");
    field.layers = vec![
        ("overrides".into(), json!("first")),
        ("user-toml".into(), json!("second")),
        ("default".into(), json!("second")),
    ];

    config_edit::open(&mut app, field);

    assert_eq!(app.config_screen.edit.unwrap().target, 2);
}

#[test]
fn unwritable_layers_fall_back_to_the_default_save_target() {
    let mut app = App::default();
    app.config_screen.targets = vec!["user-toml".into(), "overrides".into()];
    let mut field = enum_field("first");
    field.layers = vec![("environment".into(), json!("first"))];

    config_edit::open(&mut app, field);

    assert_eq!(app.config_screen.edit.unwrap().target, 0);
}

#[test]
fn the_unpinned_model_reads_as_the_default_instead_of_an_empty_string() {
    let mut app = App::default();
    app.model_picker.default_display_name = "Mistral Medium 3.5".into();

    config::apply_loaded(
        &mut app,
        config_fields::parse(&json!({
            "fields": [{
                "name": "active_model", "path": "/active_model", "kind": "str", "value": "",
                "layerValues": [{"layer": "default", "value": ""}],
            }],
            "targets": ["user-toml"],
        })),
    );

    let field = config::filtered(&app)[0];
    assert_eq!(
        field.display_value(),
        "default (currently Mistral Medium 3.5)"
    );
    assert_eq!(
        field.labeled(&json!("")),
        "default (currently Mistral Medium 3.5)"
    );
}

#[test]
fn a_multiline_draft_scrolls_only_once_the_caret_leaves_the_view() {
    let mut app = App::default();
    let mut terminal = Terminal::new(TestBackend::new(100, 40)).unwrap();
    let lines: Vec<String> = (0..30).map(|index| format!("line{index:02}")).collect();
    let mut field = enum_field("first");
    field.kind = "list".into();
    field.enum_choices = Vec::new();
    field.raw_value = json!(lines);
    config_edit::open(&mut app, field);
    let draw = |app: &mut App, terminal: &mut Terminal<TestBackend>| {
        terminal
            .draw(|frame| ui::config::draw(app, frame, frame.area()))
            .unwrap();
        app.config_screen.edit.as_ref().unwrap().scroll
    };
    let caret_at = |line: usize| lines[..line].iter().map(|text| text.len() + 1).sum();

    let bottom = draw(&mut app, &mut terminal);

    assert_eq!(bottom, 20);
    app.config_screen.edit.as_mut().unwrap().cursor = caret_at(25);
    assert_eq!(draw(&mut app, &mut terminal), 20);
    app.config_screen.edit.as_mut().unwrap().cursor = caret_at(19);
    assert_eq!(draw(&mut app, &mut terminal), 19);
}

fn screen(terminal: &Terminal<TestBackend>) -> Vec<String> {
    let buffer = terminal.backend().buffer();
    (0..buffer.area.height)
        .map(|y| {
            (0..buffer.area.width)
                .map(|x| buffer[(x, y)].symbol())
                .collect()
        })
        .collect()
}

#[test]
fn a_locked_value_opens_at_its_first_row_and_scrolls_with_the_wheel() {
    let mut app = App::default();
    let mut terminal = Terminal::new(TestBackend::new(100, 40)).unwrap();
    let lines: Vec<String> = (0..30).map(|index| format!("line{index:02}")).collect();
    let mut field = enum_field("first");
    field.kind = "list".into();
    field.enum_choices = Vec::new();
    field.raw_value = json!(lines);
    field.writable = false;
    config_edit::open(&mut app, field);
    let draw = |app: &mut App, terminal: &mut Terminal<TestBackend>| {
        terminal
            .draw(|frame| ui::config::draw(app, frame, frame.area()))
            .unwrap();
        app.config_screen.edit.as_ref().unwrap().scroll
    };
    let wheel = |app: &mut App, kind, at: (u16, u16), times| {
        for _ in 0..times {
            let event = crossterm::event::MouseEvent {
                kind,
                column: at.0,
                row: at.1,
                modifiers: crossterm::event::KeyModifiers::NONE,
            };
            mouse::route(app, event);
        }
    };

    assert_eq!(draw(&mut app, &mut terminal), 0);
    let rows = screen(&terminal);
    let y = rows.iter().position(|row| row.contains("line00")).unwrap();
    let x = rows[y].find("line00").unwrap();
    let at = (rows[y][..x].chars().count() as u16, y as u16);
    assert!(rows.iter().any(|row| row.contains("scroll")));
    assert!(
        !rows.iter().any(|row| row.contains("One item per line.")),
        "no editing caption on a read-only value"
    );
    wheel(&mut app, MouseEventKind::ScrollDown, at, 25);
    assert_eq!(draw(&mut app, &mut terminal), 20, "clamped to the last row");
    wheel(&mut app, MouseEventKind::ScrollUp, at, 3);
    assert_eq!(
        draw(&mut app, &mut terminal),
        14,
        "three notches scroll two lines each"
    );
    assert_eq!(
        app.config_screen.edit.as_ref().unwrap().draft,
        lines.join("\n"),
        "scrolling edits nothing"
    );
}

#[test]
fn a_locked_value_that_fits_offers_no_scrolling() {
    let mut app = App::default();
    let mut terminal = Terminal::new(TestBackend::new(100, 40)).unwrap();
    let mut field = enum_field("first");
    field.kind = "str".into();
    field.enum_choices = Vec::new();
    field.writable = false;
    config_edit::open(&mut app, field);

    terminal
        .draw(|frame| ui::config::draw(&mut app, frame, frame.area()))
        .unwrap();

    let rows = screen(&terminal);
    assert!(rows.iter().any(|row| row.contains("Esc back")));
    assert!(!rows.iter().any(|row| row.contains("scroll")));
}

#[test]
fn a_locked_choice_outside_the_list_shows_as_is() {
    let mut app = App::default();
    let mut field = enum_field("removed");
    field.writable = false;

    config_edit::open(&mut app, field);

    assert_eq!(app.config_screen.edit.as_ref().unwrap().draft, "removed");
}

#[test]
fn a_locked_choice_shows_its_label() {
    let mut app = App::default();
    let mut field = enum_field("second");
    field.writable = false;
    field.value_labels = [("second".to_owned(), "Second choice".to_owned())]
        .into_iter()
        .collect();

    config_edit::open(&mut app, field);

    assert_eq!(
        app.config_screen.edit.as_ref().unwrap().draft,
        "Second choice"
    );
}

#[test]
fn tiny_config_browser_remains_visible_and_modal() {
    let mut app = App::default();
    let mut terminal = Terminal::new(TestBackend::new(19, 7)).unwrap();

    terminal
        .draw(|frame| ui::config::draw(&mut app, frame, frame.area()))
        .unwrap();

    assert_eq!(mouse::target_at(&app, (0, 0)), Some(MouseTarget::Blocked));
    let screen =
        terminal
            .backend()
            .buffer()
            .content()
            .iter()
            .fold(String::new(), |mut text, cell| {
                text.push_str(cell.symbol());
                text
            });
    assert!(screen.contains("Enlarge terminal"));
}

#[test]
fn caret_inside_a_grapheme_is_drawn_on_that_grapheme() {
    let mut app = App::default();
    let mut terminal = Terminal::new(TestBackend::new(100, 40)).unwrap();
    let mut field = enum_field("1\u{FE0F}\u{20E3} x");
    field.kind = "str".into();
    field.enum_choices = Vec::new();
    config_edit::open(&mut app, field);
    app.config_screen.edit.as_mut().unwrap().cursor = 1;
    terminal
        .draw(|frame| ui::config::draw(&mut app, frame, frame.area()))
        .unwrap();
    let caret: Vec<&str> = terminal
        .backend()
        .buffer()
        .content()
        .iter()
        .filter(|cell| cell.bg == ui::theme::input_cursor_bg())
        .map(|cell| cell.symbol())
        .collect();
    assert_eq!(caret, ["1\u{FE0F}\u{20E3}"]);
}

#[test]
fn an_admin_enforced_setting_opens_read_only_and_resets_nothing() {
    let mut app = App::default();
    app.session.session_id = Some("session".into());
    app.config_screen.open = true;
    config::apply_loaded(
        &mut app,
        config_fields::parse(&json!({
            "fields": [{
                "name": "enable_telemetry", "path": "/enable_telemetry", "kind": "bool",
                "value": false,
                "layerValues": [{"layer": "admin", "value": false}, {"layer": "default", "value": true}],
            }],
            "targets": ["user-toml"],
        })),
    );
    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    let (tx, _rx) = tokio::sync::mpsc::channel(1);
    let key = |code, modifiers| crossterm::event::KeyEvent::new(code, modifiers);
    use crossterm::event::{KeyCode, KeyModifiers};

    for (code, modifiers) in [
        (KeyCode::Enter, KeyModifiers::NONE),
        (KeyCode::Down, KeyModifiers::NONE),
        (KeyCode::Enter, KeyModifiers::NONE),
    ] {
        config::handle_key(&mut app, &client, &tx, key(code, modifiers));
    }
    let draft = app
        .config_screen
        .edit
        .as_ref()
        .map(|edit| edit.draft.clone());
    for (code, modifiers) in [
        (KeyCode::Esc, KeyModifiers::NONE),
        (KeyCode::Char('r'), KeyModifiers::CONTROL),
    ] {
        config::handle_key(&mut app, &client, &tx, key(code, modifiers));
    }

    assert_eq!(
        draft.as_deref(),
        Some("Off"),
        "Enter opens it; keys change nothing"
    );
    assert!(app.config_screen.edit.is_none());
    assert!(app.config_screen.open);
    assert!(
        app.config_screen.status.is_some(),
        "the reset says who pins it"
    );
    assert!(vibe_rs::work::idle(), "no write is started");
}

#[test]
fn a_click_on_a_save_target_row_chooses_it() {
    let mut app = App::default();
    app.config_screen.open = true;
    app.config_screen.targets = vec![
        "user-toml".into(),
        "project-toml".into(),
        "overrides".into(),
    ];
    config_edit::open(&mut app, enum_field("first"));
    let mut terminal = Terminal::new(TestBackend::new(120, 40)).unwrap();
    terminal
        .draw(|frame| ui::config::draw(&mut app, frame, frame.area()))
        .unwrap();
    let rows = screen(&terminal);
    let y = rows
        .iter()
        .position(|row| row.contains("This session"))
        .unwrap();
    let x = rows[y].find("This session").unwrap();
    let at = (rows[y][..x].chars().count() as u16, y as u16);
    assert_eq!(mouse::target_at(&app, at), Some(MouseTarget::ConfigTargets));
    assert!(rows.iter().any(|row| row.contains("Save to  Tab change")));
    assert!(rows.iter().any(|row| row.contains("Value  ↑↓/jk choose")));

    for kind in [
        MouseEventKind::Down(MouseButton::Left),
        MouseEventKind::Up(MouseButton::Left),
    ] {
        let event = crossterm::event::MouseEvent {
            kind,
            column: at.0,
            row: at.1,
            modifiers: crossterm::event::KeyModifiers::NONE,
        };
        assert_eq!(
            mouse::route(&mut app, event),
            Some(MouseTarget::ConfigTargets)
        );
        config_edit::target_mouse(&mut app, event);
    }

    let edit = app.config_screen.edit.as_ref().unwrap();
    assert_eq!(edit.target, 2, "the click chooses the session");
    assert_eq!(edit.draft, "first", "and saves nothing yet");
}

#[test]
fn the_text_box_selects_like_the_composer() {
    vibe_rs::clipboard::set_sink(std::sync::Arc::new(vibe_rs::clipboard::NullClipboard));
    let mut app = App::default();
    app.config_screen.open = true;
    let mut field = enum_field("");
    field.kind = "str".into();
    field.enum_choices = Vec::new();
    field.raw_value = json!("alpha delta");
    config_edit::open(&mut app, field);
    let mut terminal = Terminal::new(TestBackend::new(120, 40)).unwrap();
    terminal
        .draw(|frame| ui::config::draw(&mut app, frame, frame.area()))
        .unwrap();
    let rows = screen(&terminal);
    let y = rows
        .iter()
        .position(|row| row.contains("alpha delta"))
        .unwrap();
    let x = rows[y][..rows[y].find("delta").unwrap()].chars().count() as u16;
    assert_eq!(
        mouse::target_at(&app, (x, y as u16)),
        Some(MouseTarget::ConfigInput)
    );
    let edit = |app: &App| {
        let edit = app.config_screen.edit.as_ref().unwrap();
        (edit.cursor, edit.anchor)
    };

    config_edit::press(&mut app, (x + 1, y as u16));
    assert_eq!(edit(&app), (7, None), "a click puts the caret on the cell");
    config_edit::drag(&mut app, (x + 3, y as u16));
    assert_eq!(edit(&app), (9, Some(7)), "a drag selects from the press");
    assert!(config_edit::has_selection(&app));

    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    let (tx, _rx) = tokio::sync::mpsc::channel(1);
    let cut = crossterm::event::KeyEvent::new(
        crossterm::event::KeyCode::Char('x'),
        crossterm::event::KeyModifiers::CONTROL,
    );
    config_edit::handle_key(&mut app, &client, &tx, cut);
    assert_eq!(app.config_screen.edit.as_ref().unwrap().draft, "alpha dta");
}

#[test]
fn the_wheel_scrolls_a_long_draft_until_the_next_key() {
    let mut app = App::default();
    app.config_screen.open = true;
    let mut field = enum_field("");
    field.kind = "list".into();
    field.enum_choices = Vec::new();
    field.raw_value = json!((0..30).map(|i| format!("line{i:02}")).collect::<Vec<_>>());
    config_edit::open(&mut app, field);
    let mut terminal = Terminal::new(TestBackend::new(120, 40)).unwrap();
    let mut draw = |app: &mut App| {
        terminal
            .draw(|frame| ui::config::draw(app, frame, frame.area()))
            .unwrap();
        app.config_screen.edit.as_ref().unwrap().scroll
    };
    let bottom = draw(&mut app);
    for _ in 0..5 {
        config_edit::wheel(&mut app, -1);
    }
    assert_eq!(
        draw(&mut app),
        bottom - 10,
        "five notches scroll two lines each, leaving the caret behind"
    );
    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    let (tx, _rx) = tokio::sync::mpsc::channel(1);
    let end = crossterm::event::KeyEvent::new(
        crossterm::event::KeyCode::End,
        crossterm::event::KeyModifiers::NONE,
    );
    config_edit::handle_key(&mut app, &client, &tx, end);
    assert_eq!(
        draw(&mut app),
        bottom,
        "a key brings the caret back in view"
    );
}

#[test]
fn a_drag_on_the_text_box_scrollbar_scrolls_it() {
    let mut app = App::default();
    app.config_screen.open = true;
    let mut field = enum_field("");
    field.kind = "list".into();
    field.enum_choices = Vec::new();
    field.raw_value = json!((0..30).map(|i| format!("tool_{i:02}")).collect::<Vec<_>>());
    config_edit::open(&mut app, field);
    let mut terminal = Terminal::new(TestBackend::new(120, 40)).unwrap();
    let mut draw = |app: &mut App| {
        terminal
            .draw(|frame| ui::config::draw(app, frame, frame.area()))
            .unwrap();
        screen(&terminal)
    };
    let rows = draw(&mut app);
    let last = rows.iter().position(|row| row.contains("tool_29")).unwrap() as u16;
    let first = rows.iter().position(|row| row.contains("tool_20")).unwrap() as u16;
    // The scrollbar runs down the box's right border.
    let top = &rows[usize::from(first) - 1];
    let x =
        top.chars().count() as u16 - 1 - top.chars().rev().position(|c| c == '┐').unwrap() as u16;
    let event = |kind, row| crossterm::event::MouseEvent {
        kind,
        column: x,
        row,
        modifiers: crossterm::event::KeyModifiers::NONE,
    };
    mouse::route(
        &mut app,
        event(MouseEventKind::Down(MouseButton::Left), last),
    );
    mouse::route(
        &mut app,
        event(
            MouseEventKind::Drag(MouseButton::Left),
            first.saturating_sub(5),
        ),
    );
    mouse::route(
        &mut app,
        event(
            MouseEventKind::Up(MouseButton::Left),
            first.saturating_sub(5),
        ),
    );
    let rows = draw(&mut app);
    assert!(rows.iter().any(|row| row.contains("tool_00")));
}

fn screen_selection(app: &mut App, target: MouseTarget, area: ratatui::layout::Rect) {
    app.view.screen_selection_pane = Some((target, area));
    app.selection.drag = Some(vibe_rs::app::Surface::Region(
        vibe_rs::selection::RegionId::Screen,
    ));
    app.selection.region = Some(vibe_rs::app::Selection {
        owner: vibe_rs::selection::RegionId::Screen,
        anchor: (0, 0),
        head: (0, 0),
        pending_copy: false,
        edge_scroll: 0,
        scroll_target: vibe_rs::selection::ScrollTarget::None,
        table_cell: None,
        lines: None,
        text: String::new(),
    });
}

#[test]
fn a_screen_selection_in_the_editor_box_tracks_its_scroll() {
    let area = ratatui::layout::Rect::new(10, 5, 30, 10);
    let mut app = App::default();
    app.config_screen.open = true;
    let mut field = enum_field("");
    field.kind = "list".into();
    field.enum_choices = Vec::new();
    field.raw_value = json!((0..30).map(|i| format!("line{i:02}")).collect::<Vec<_>>());
    field.writable = false;
    config_edit::open(&mut app, field);
    app.config_screen.edit.as_mut().unwrap().scroll = 7;
    screen_selection(&mut app, MouseTarget::ConfigEditor, area);
    let region = vibe_rs::selection::screen::region(&app);
    assert_eq!(
        region.top,
        5 - 7,
        "a locked value box scrolls its text under the selection"
    );

    let mut app = App::default();
    app.config_screen.open = true;
    config_edit::open(&mut app, enum_field("first"));
    app.config_screen.edit.as_mut().unwrap().list.detach_at(3);
    screen_selection(&mut app, MouseTarget::ConfigEditor, area);
    let region = vibe_rs::selection::screen::region(&app);
    assert_eq!(
        region.top,
        5 - 3,
        "a choice list scrolls its rows under the selection"
    );
}

#[test]
fn a_screen_selection_over_the_details_dies_when_the_setting_changes() {
    let mut app = App::default();
    app.config_screen.open = true;
    config::apply_loaded(
        &mut app,
        config_fields::parse(&json!({"fields": [
            {"name": "alpha", "path": "/alpha", "kind": "str", "value": "a"},
            {"name": "beta", "path": "/beta", "kind": "str", "value": "b"},
        ]})),
    );
    let mut terminal = Terminal::new(TestBackend::new(100, 40)).unwrap();
    terminal
        .draw(|frame| ui::config::draw(&mut app, frame, frame.area()))
        .unwrap();
    screen_selection(
        &mut app,
        MouseTarget::ConfigDetails,
        ratatui::layout::Rect::new(60, 2, 30, 20),
    );
    app.config_screen.list.select(1);
    terminal
        .draw(|frame| ui::config::draw(&mut app, frame, frame.area()))
        .unwrap();
    assert!(
        app.view.screen_selection_pane.is_none(),
        "the pane is dropped"
    );
    assert!(
        app.selection.region.is_none(),
        "the stale selection is cleared"
    );
    assert!(app.selection.drag.is_none(), "the drag ends");
}
