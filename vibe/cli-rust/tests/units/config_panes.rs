//! `/config` groups: Common first, server order, and keys that move between the sidebar and the settings.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::config::{self, Pane};
use vibe_rs::config_fields;
use vibe_rs::focus::tab_navigates;

use crate::support::{key, render, rows, stub};

fn field(name: &str, group: &str, popular: bool) -> Value {
    json!({"name": name, "group": group, "popular": popular, "path": format!("/{name}"), "kind": "int", "value": 1})
}

fn opened(fields: Vec<Value>, groups: Value) -> App {
    let mut app = App::default();
    app.config_screen.open = true;
    let loaded = config_fields::parse(&json!({"fields": fields, "groups": groups}));
    config::apply_loaded(&mut app, loaded);
    app
}

fn sample() -> App {
    opened(
        vec![
            field("theme", "Interface", true),
            field("api_timeout", "Network", false),
            field("cursor_blink", "Interface", false),
            field("old_server_field", "", false),
        ],
        json!([
            {"name": "Models", "description": "Models"},
            {"name": "Interface", "description": "Look"},
            {"name": "Network", "description": "Net"},
        ]),
    )
}

fn press(app: &mut App, code: KeyCode) {
    let (tx, _rx) = mpsc::channel(1);
    config::handle_key(app, &stub(), &tx, key(code));
}

fn group_names(app: &App) -> Vec<&str> {
    app.config_screen
        .groups
        .iter()
        .map(|group| group.name.as_str())
        .collect()
}

fn listed(app: &App) -> Vec<&str> {
    config::filtered(app)
        .into_iter()
        .map(|field| field.name.as_str())
        .collect()
}

#[test]
fn groups_put_common_first_keep_the_server_order_and_skip_empty_ones() {
    let app = sample();
    assert_eq!(
        group_names(&app),
        ["Common", "Interface", "Network", "Other"]
    );
    assert_eq!(app.config_screen.groups[1].description, "Look");
    assert_eq!(listed(&app), ["theme"]);
}

#[test]
fn moving_in_the_sidebar_opens_each_group_at_its_first_setting() {
    let mut app = sample();
    app.config_screen.list.select(0);
    press(&mut app, KeyCode::Left);
    assert_eq!(config::pane(&app), Pane::Groups);
    press(&mut app, KeyCode::Char('j'));
    assert_eq!(listed(&app), ["theme", "cursor_blink"]);
    press(&mut app, KeyCode::Enter);
    assert_eq!(config::pane(&app), Pane::Settings);
    press(&mut app, KeyCode::Down);
    assert_eq!(app.config_screen.list.selected(), 1);
}

#[test]
fn tab_switches_panes_until_a_search_lists_settings() {
    let mut app = sample();
    assert!(tab_navigates(&app));
    press(&mut app, KeyCode::Tab);
    assert_eq!(config::pane(&app), Pane::Groups);
    press(&mut app, KeyCode::Char('/'));
    press(&mut app, KeyCode::Char('a'));
    assert_eq!(config::pane(&app), Pane::Settings);
    assert!(!tab_navigates(&app));
}

#[test]
fn esc_goes_back_to_the_groups_on_a_narrow_screen_then_closes() {
    let mut app = sample();
    app.config_screen.single_pane = true;
    press(&mut app, KeyCode::Esc);
    assert!(app.config_screen.open);
    assert_eq!(config::pane(&app), Pane::Groups);
    press(&mut app, KeyCode::Esc);
    assert!(!app.config_screen.open);
}

#[test]
fn esc_closes_from_the_settings_when_both_panes_show() {
    let mut app = sample();
    press(&mut app, KeyCode::Esc);
    assert!(!app.config_screen.open);
}

#[test]
fn a_refresh_keeps_the_open_group() {
    let mut app = sample();
    config::open_group(&mut app, 2);
    let loaded = config_fields::parse(&json!({
        "fields": [field("api_timeout", "Network", false), field("old_server_field", "", false)],
        "groups": [{"name": "Network"}],
    }));
    config::apply_loaded(&mut app, loaded);
    assert_eq!(group_names(&app), ["Network", "Other"]);
    assert_eq!(listed(&app), ["api_timeout"]);
}

fn shadow_editor() -> App {
    let mut app = App::default();
    let loaded = config_fields::parse(&json!({
        "fields": [{"name": "theme", "path": "/theme", "kind": "str", "value": "dark",
            "shadowedBy": {"user-toml": "project-toml"},
            "layerValues": [{"layer": "project-toml", "value": "dark"}, {"layer": "default", "value": "auto"}]}],
        "targets": ["user-toml", "project-toml", "overrides"],
    }));
    config::apply_loaded(&mut app, loaded);
    let field = app.config_screen.fields[0].clone();
    vibe_rs::config_edit::open(&mut app, field);
    app
}

fn shadow(app: &mut App, target: usize) -> Option<String> {
    app.config_screen.edit.as_mut().unwrap().target = target;
    vibe_rs::config_edit::shadowed_by(app)
}

#[test]
fn the_shadow_warning_names_the_layer_the_server_says_decides() {
    let mut app = shadow_editor();
    assert_eq!(shadow(&mut app, 0).as_deref(), Some("project-toml"));
    assert_eq!(shadow(&mut app, 1), None);
    assert_eq!(shadow(&mut app, 2), None);
}

#[test]
fn a_group_click_while_editing_closes_the_editor_on_release_only() {
    use crossterm::event::{KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
    let mut app = sample();
    let field = app.config_screen.fields[0].clone();
    vibe_rs::config_edit::open(&mut app, field);
    let at = (3, 5);
    app.config_screen
        .group_list
        .layout_rows(4, ratatui::layout::Rect::new(0, 4, 20, 4));
    let event = |kind| MouseEvent {
        kind,
        column: at.0,
        row: at.1,
        modifiers: KeyModifiers::NONE,
    };

    config::handle_group_mouse(&mut app, event(MouseEventKind::Down(MouseButton::Left)));
    assert!(
        app.config_screen.edit.is_some(),
        "the press alone changes nothing on screen"
    );
    config::handle_group_mouse(&mut app, event(MouseEventKind::Up(MouseButton::Left)));
    assert!(app.config_screen.edit.is_none());
    assert_eq!(listed(&app), ["theme", "cursor_blink"]);
}

#[test]
fn reopening_the_open_group_from_a_search_starts_at_its_first_setting() {
    let mut app = sample();
    let open = app.config_screen.group_list.selected();
    app.config_screen.search.query = "e".into();
    app.config_screen.list.select(1);
    config::open_group(&mut app, open);
    assert!(app.config_screen.search.query.is_empty());
    assert_eq!(app.config_screen.list.selected(), 0);
}

#[test]
fn reopening_config_shows_the_details_from_the_top() {
    let mut app = sample();
    app.config_screen.details.show("theme", 40, 5);
    app.config_screen.details.scroll_by(true, 10);
    let (tx, _rx) = mpsc::channel(1);
    config::open(&mut app, &stub(), &tx);
    assert_eq!(app.config_screen.details.scroll, 0);
}

#[test]
fn a_focused_search_steers_the_keys_to_the_settings_with_an_empty_query() {
    let mut app = sample();
    config::open_group(&mut app, 1);
    press(&mut app, KeyCode::Left);
    assert_eq!(config::pane(&app), Pane::Groups);
    press(&mut app, KeyCode::Char('/'));
    assert!(app.config_screen.search.focused);
    assert_eq!(config::pane(&app), Pane::Settings);
    press(&mut app, KeyCode::Down);
    assert_eq!(app.config_screen.group_list.selected(), 1);
    assert_eq!(app.config_screen.list.selected(), 1);
    press(&mut app, KeyCode::Enter);
    assert!(app.config_screen.edit.is_some());
}

#[test]
fn stepping_a_single_group_sidebar_keeps_the_settings_selection() {
    let mut app = opened(
        vec![
            field("theme", "Interface", false),
            field("cursor_blink", "Interface", false),
        ],
        json!([{"name": "Interface", "description": "Look"}]),
    );
    assert_eq!(app.config_screen.groups.len(), 1);
    config::open_group(&mut app, 0);
    app.config_screen.list.select(1);
    press(&mut app, KeyCode::Left);
    press(&mut app, KeyCode::Down);
    assert_eq!(app.config_screen.group_list.selected(), 0);
    assert_eq!(app.config_screen.list.selected(), 1);
}

#[test]
fn a_reload_repoints_the_open_editor_at_its_layer() {
    let mut app = shadow_editor();
    assert_eq!(app.config_screen.edit.as_ref().unwrap().target, 1);
    let loaded = config_fields::parse(&json!({
        "fields": [{"name": "theme", "path": "/theme", "kind": "str", "value": "dark",
            "layerValues": [{"layer": "project-toml", "value": "dark"}]}],
        "targets": ["overrides", "user-toml", "project-toml"],
    }));
    config::apply_loaded(&mut app, loaded);
    let edit = app.config_screen.edit.as_ref().unwrap();
    assert_eq!(edit.target, 2);
    assert_eq!(edit.targets.selected(), 2);
}

#[test]
fn a_reload_without_the_editors_layer_closes_it() {
    let mut app = shadow_editor();
    let loaded = config_fields::parse(&json!({
        "fields": [{"name": "theme", "path": "/theme", "kind": "str", "value": "dark"}],
        "targets": ["overrides"],
    }));
    config::apply_loaded(&mut app, loaded);
    assert!(app.config_screen.edit.is_none());
}

#[test]
fn a_group_click_keeps_a_changed_draft_and_says_how_to_save_it() {
    use crossterm::event::{KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
    let mut app = sample();
    let field = app.config_screen.fields[0].clone();
    vibe_rs::config_edit::open(&mut app, field);
    app.config_screen.edit.as_mut().unwrap().draft.push('9');
    app.config_screen
        .group_list
        .layout_rows(4, ratatui::layout::Rect::new(0, 4, 20, 4));
    let opened = app.config_screen.group_list.selected();
    for kind in [
        MouseEventKind::Down(MouseButton::Left),
        MouseEventKind::Up(MouseButton::Left),
    ] {
        let event = MouseEvent {
            kind,
            column: 3,
            row: 5,
            modifiers: KeyModifiers::NONE,
        };
        config::handle_group_mouse(&mut app, event);
    }
    assert!(app.config_screen.edit.is_some(), "the change is kept");
    assert_eq!(app.config_screen.group_list.selected(), opened);
    let status = app.config_screen.status.as_ref().unwrap();
    assert!(status.text.starts_with("Unsaved changes"));
}

#[test]
fn shift_arrows_scroll_the_details_without_moving_the_list() {
    use crossterm::event::{KeyEvent, KeyModifiers};
    let mut app = sample();
    app.config_screen.details.show("theme", 20, 5);
    let selected = app.config_screen.list.selected();
    let (tx, _rx) = mpsc::channel(1);
    let shift_down = KeyEvent::new(KeyCode::Down, KeyModifiers::SHIFT);
    config::handle_key(&mut app, &stub(), &tx, shift_down);
    config::handle_key(&mut app, &stub(), &tx, shift_down);
    assert_eq!(app.config_screen.details.scroll, 2);
    assert_eq!(app.config_screen.list.selected(), selected);
    let shift_up = KeyEvent::new(KeyCode::Up, KeyModifiers::SHIFT);
    config::handle_key(&mut app, &stub(), &tx, shift_up);
    assert_eq!(app.config_screen.details.scroll, 1);
}

#[test]
fn a_reload_refreshes_the_open_editors_field_and_keeps_a_changed_draft() {
    let mut app = shadow_editor();
    app.config_screen.edit.as_mut().unwrap().draft.push('!');
    let draft = app.config_screen.edit.as_ref().unwrap().draft.clone();
    let loaded = config_fields::parse(&json!({
        "fields": [{"name": "theme", "path": "/theme", "kind": "str", "value": "dark",
            "shadowedBy": {"user-toml": "environment"},
            "layerValues": [{"layer": "environment", "value": "dark"}]}],
        "targets": ["user-toml", "project-toml", "overrides"],
    }));
    config::apply_loaded(&mut app, loaded);
    assert_eq!(shadow(&mut app, 0).as_deref(), Some("environment"));
    assert_eq!(app.config_screen.edit.as_ref().unwrap().draft, draft);
}

fn long_description() -> App {
    let long = "Sentence of a long description. ".repeat(30);
    opened(
        vec![
            json!({"name": "api_timeout", "group": "Network", "popular": true, "path": "/api_timeout", "kind": "float", "value": 720.0, "description": long}),
        ],
        json!([{"name": "Network", "description": "Net"}]),
    )
}

fn screen(app: &mut App, width: u16, height: u16) -> Vec<String> {
    rows(&render(width, height, |frame| {
        vibe_rs::ui::draw(app, frame)
    }))
}

#[test]
fn the_first_frame_of_a_long_description_shows_its_scroll_hint() {
    let mut app = long_description();
    let first = screen(&mut app, 120, 20);
    assert!(first[18].contains("Shift+↑↓ scroll details"), "{first:#?}");
    assert_eq!(screen(&mut app, 120, 20), first);
}

#[test]
fn a_scroll_hint_that_wraps_the_footer_shows_from_the_first_frame() {
    let mut app = long_description();
    let first = screen(&mut app, 100, 30);
    let footer = first[27..29].concat();
    assert!(footer.contains("Shift+↑↓ scroll details"), "{first:#?}");
    assert!(first.concat().contains("Sentence of a long"), "{first:#?}");
    assert_eq!(screen(&mut app, 100, 30), first);
}

#[test]
fn a_scroll_hint_whose_footer_would_hide_the_details_is_left_out() {
    let mut app = long_description();
    let first = screen(&mut app, 90, 17);
    assert!(!first.concat().contains("scroll details"), "{first:#?}");
    assert!(first.concat().contains("Sentence of a long"), "{first:#?}");
    assert_eq!(screen(&mut app, 90, 17), first);
}

#[test]
fn the_groups_pane_alone_shows_no_scroll_hint() {
    let mut app = long_description();
    let settings = screen(&mut app, 50, 30);
    assert!(
        settings.concat().contains("scroll details"),
        "{settings:#?}"
    );
    press(&mut app, KeyCode::Esc);
    assert_eq!(config::pane(&app), Pane::Groups);
    let groups = screen(&mut app, 50, 30);
    assert!(!groups.concat().contains("scroll details"), "{groups:#?}");
}
