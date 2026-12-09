//! `/plugins` lists installed plugins that are off and turns plugins on or off.

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::hints::action;
use vibe_rs::plugins::rows::{self, Row};
use vibe_rs::plugins::{self, text, Event};
use vibe_rs::server::{LocalPluginSummary, PluginCatalogState};

use crate::plugins::{catalog, entry};
use crate::support::wired::Wired;

fn off(name: &str, description: &str) -> LocalPluginSummary {
    LocalPluginSummary {
        name: name.to_owned(),
        description: description.to_owned(),
        ..Default::default()
    }
}

fn with_off() -> PluginCatalogState {
    let mut state = catalog(json!({"plugins": [entry("alpha", "1")]}));
    state.off = vec![
        off("herdr", "Reports the session to herdr"),
        off("zeta", ""),
    ];
    state
}

#[test]
fn off_plugins_follow_the_session_ones_and_filter_by_description() {
    let mut app = App::default();
    plugins::apply_event(&mut app, Event::Read(Ok(Some(with_off()))));
    assert_eq!(
        rows::rows(&app.plugins),
        [
            Row::Entry(0),
            Row::Blank,
            Row::Heading("Off"),
            Row::Off(0),
            Row::Off(1)
        ]
    );
    app.plugins.filter.query = "HERDR".to_owned();
    assert_eq!(
        rows::rows(&app.plugins),
        [
            Row::Note("No plugins match this filter"),
            Row::Blank,
            Row::Heading("Off"),
            Row::Off(0)
        ]
    );
}

#[test]
fn only_off_plugins_still_open_the_browser() {
    let mut app = App::default();
    let state = PluginCatalogState {
        off: vec![off("herdr", "")],
        ..Default::default()
    };
    plugins::apply_event(&mut app, Event::Read(Ok(Some(state))));
    assert!(app.plugins.open);
}

#[test]
fn hints_offer_the_action_of_the_highlighted_row() {
    let mut app = App::default();
    plugins::apply_event(&mut app, Event::Read(Ok(Some(with_off()))));
    let actions = |app: &App| -> Vec<&str> {
        rows::help(&app.plugins)
            .into_iter()
            .map(|(_, action)| action)
            .collect()
    };
    assert!(actions(&app).contains(&action::DISABLE));
    assert!(!actions(&app).contains(&action::ENABLE));
    app.plugins.list.select(3);
    assert!(actions(&app).contains(&action::ENABLE));
    assert!(!actions(&app).contains(&action::VIEW));
}

#[tokio::test]
async fn e_turns_the_highlighted_off_plugin_on_in_the_session_folder() {
    let mut wired = Wired::ready();
    wired.app.session.cwd = Some("/work".to_owned());
    plugins::apply_event(&mut wired.app, Event::Read(Ok(Some(with_off()))));
    plugins::handle_key(
        &mut wired.app,
        &wired.client,
        crate::support::key(KeyCode::Char('e')),
    );
    assert!(
        !wired.app.plugins.reloading,
        "e does nothing on a running plugin"
    );
    wired.app.plugins.list.select(3);
    plugins::handle_key(
        &mut wired.app,
        &wired.client,
        crate::support::key(KeyCode::Char('d')),
    );
    assert!(
        !wired.app.plugins.reloading,
        "d does nothing on an off plugin"
    );
    plugins::handle_key(
        &mut wired.app,
        &wired.client,
        crate::support::key(KeyCode::Char('e')),
    );
    assert!(wired.app.plugins.reloading);
    let frame = wired.next_frame().await;
    assert_eq!(frame["method"], "plugins/local/setEnabled");
    assert_eq!(
        frame["params"],
        json!({"name": "herdr", "enabled": true, "projectRoot": "/work", "trustWorkspace": false})
    );
}

#[tokio::test]
async fn d_turns_a_session_plugin_off_and_a_refusal_lands_in_the_transcript() {
    let mut wired = Wired::ready();
    plugins::apply_event(&mut wired.app, Event::Read(Ok(Some(with_off()))));
    plugins::handle_key(
        &mut wired.app,
        &wired.client,
        crate::support::key(KeyCode::Char('d')),
    );
    let frame = wired.next_frame().await;
    assert_eq!(frame["params"]["name"], "alpha");
    assert_eq!(frame["params"]["enabled"], false);
    plugins::apply_event(
        &mut wired.app,
        Event::Failed("Failed to turn alpha off: locked".into()),
    );
    assert!(!wired.app.plugins.reloading);
    assert!(wired.app.plugins.open);
}

#[test]
fn a_toggle_keeps_the_highlight_on_the_plugin_it_moved() {
    let mut app = App::default();
    plugins::apply_event(&mut app, Event::Read(Ok(Some(with_off()))));
    app.plugins.list.select(3);
    let mut after = catalog(json!({"plugins": [entry("alpha", "1"), entry("herdr", "2")]}));
    after.off = vec![off("zeta", "")];
    let changes = text::changes(&with_off(), &after);
    plugins::apply_event(&mut app, Event::Reloaded(Ok(Some((changes, after)))));
    assert_eq!(rows::selected_name(&app.plugins).as_deref(), Some("herdr"));
}

#[tokio::test]
async fn a_plugin_another_layer_fixes_offers_no_switch() {
    let mut wired = Wired::ready();
    let mut state = with_off();
    state.fixed = vec!["alpha".to_owned()];
    plugins::apply_event(&mut wired.app, Event::Read(Ok(Some(state))));
    let actions: Vec<&str> = rows::help(&wired.app.plugins)
        .into_iter()
        .map(|(_, action)| action)
        .collect();
    assert!(!actions.contains(&action::DISABLE));
    plugins::handle_key(
        &mut wired.app,
        &wired.client,
        crate::support::key(KeyCode::Char('d')),
    );
    assert!(!wired.app.plugins.reloading);
}

#[test]
fn a_failed_off_list_shows_its_error_under_off() {
    let mut app = App::default();
    let mut state = catalog(json!({"plugins": [entry("alpha", "1")]}));
    state.off_error = Some("config unreadable".to_owned());
    plugins::apply_event(&mut app, Event::Read(Ok(Some(state))));
    assert_eq!(
        rows::rows(&app.plugins)[1..],
        [
            Row::Blank,
            Row::Heading("Off"),
            Row::Dim("Failed to list them: config unreadable".to_owned())
        ]
    );
}

#[test]
fn a_failed_off_list_opens_the_browser_even_with_no_plugin_running() {
    let mut app = App::default();
    let state = PluginCatalogState {
        off_error: Some("config unreadable".to_owned()),
        ..Default::default()
    };
    plugins::apply_event(&mut app, Event::Read(Ok(Some(state))));
    assert!(app.plugins.open);
}

#[test]
fn reload_report_says_a_plugin_turned_off_is_off_not_uninstalled() {
    let before = catalog(json!({"plugins": [entry("alpha", "1")]}));
    let after = PluginCatalogState {
        off: vec![off("alpha", "")],
        ..Default::default()
    };
    assert_eq!(
        text::reload_report(&text::changes(&before, &after), &after),
        "Plugins reloaded.\n\n- `-` `alpha` — turned off"
    );
}
