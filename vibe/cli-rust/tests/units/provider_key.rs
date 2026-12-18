//! A model whose provider key is missing is marked in `/model`, and picking it, or a turn failing on it, asks for the key.

use std::sync::Arc;
use std::time::Duration;

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::App;
use vibe_rs::config_write::Scope;
use vibe_rs::focus::Focus;
use vibe_rs::model_picker;
use vibe_rs::provider_key::{self, Event, Then};
use vibe_rs::server::{notification, Client, MissingApiKey};

use crate::support::{key, notify, press, redraw, rows, stub, type_text};

const CUSTOM: &str = "GLM 5.3";

pub(crate) fn config(missing: bool) -> Value {
    let missing =
        missing.then(|| json!({"provider": "custom-provider", "envVar": "CUSTOM_API_KEY"}));
    json!({
        "activeModel": {"alias": "medium", "thinking": "off"},
        "defaultModelAlias": "medium",
        "models": [
            {"alias": "medium", "thinking": "off", "thinkingLevels": ["off", "low"]},
            {"alias": "glm-5.3", "displayName": CUSTOM, "thinking": "high",
             "thinkingLevels": ["off", "high"], "missingApiKey": missing},
            {"alias": "legacy", "missingApiKey": null}
        ]
    })
}

fn runtime(missing: bool) -> Value {
    json!({"runtime": {"config": config(missing)}})
}

/// The picker open on `row` (Default, medium, legacy, the blank line, the heading, GLM 5.3).
fn picker_on(row: usize) -> App {
    let mut app = App::default();
    app.session.cwd = Some("/work".into());
    vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime(true));
    model_picker::open(&mut app, &stub());
    app.model_picker.list.highlight(row);
    app
}

/// The prompt opened by picking GLM 5.3.
pub(crate) fn prompt() -> App {
    let mut app = picker_on(5);
    model_picker::select(&mut app, &stub(), Scope::Saved);
    app
}

fn screen(app: &mut App) -> String {
    rows(&redraw(app)).join("\n")
}

pub(crate) fn stored(app: &App, outcome: Result<(), String>, config: Option<Value>) -> Event {
    Event {
        prompt_id: app.provider_key.prompt_id.clone(),
        outcome,
        error_type: None,
        config,
        cli_auth_mechanism: None,
    }
}

#[test]
fn the_missing_key_is_read_per_model_and_absent_means_none() {
    let app = picker_on(0);

    let missing: Vec<_> = app
        .model_picker
        .models
        .iter()
        .map(|m| m.missing_api_key.clone())
        .collect();

    let custom = MissingApiKey {
        provider: "custom-provider".into(),
        env_var: "CUSTOM_API_KEY".into(),
    };
    assert_eq!(missing, vec![None, Some(custom), None]);
}

#[test]
fn a_model_missing_its_key_is_listed_last_under_its_heading_with_the_variable() {
    let mut app = picker_on(0);

    let lines = rows(&redraw(&mut app));
    let position = |text: &str| {
        lines
            .iter()
            .position(|line| line.contains(text))
            .unwrap_or_else(|| panic!("{text} missing from:\n{}", lines.join("\n")))
    };

    assert_eq!(
        position("legacy") + 2,
        position(model_picker::NEEDS_API_KEY_LABEL)
    );
    assert_eq!(
        lines[position("legacy") + 1].trim_matches(|c| c == ' ' || c == '│'),
        ""
    );
    assert_eq!(
        position(model_picker::NEEDS_API_KEY_LABEL) + 1,
        position(CUSTOM)
    );
    assert!(lines[position(CUSTOM)].contains(&format!("{CUSTOM}  CUSTOM_API_KEY")));
    assert_eq!(lines.join("\n").matches("CUSTOM_API_KEY").count(), 1);
}

#[test]
fn the_heading_never_takes_the_highlight() {
    let mut app = picker_on(2);

    model_picker::navigate(&mut app, true);

    assert_eq!(
        model_picker::selected_alias(&app).as_deref(),
        Some("glm-5.3")
    );
}

#[test]
fn a_filter_matching_only_models_missing_their_key_highlights_the_first_one() {
    let mut app = picker_on(0);

    for ch in "/glm".chars() {
        assert!(model_picker::handle_search_key(
            &mut app,
            &key(KeyCode::Char(ch))
        ));
    }

    assert_eq!(
        model_picker::selected_alias(&app).as_deref(),
        Some("glm-5.3")
    );
}

#[test]
fn no_heading_when_every_model_has_its_key() {
    let mut app = picker_on(0);
    vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime(false));

    assert!(!screen(&mut app).contains(model_picker::NEEDS_API_KEY_LABEL));
}

#[test]
fn picking_a_model_missing_its_key_asks_for_it_before_the_thinking_picker() {
    let mut app = prompt();

    assert_eq!(app.focus(), Focus::ProviderKey);
    assert!(!app.thinking_picker.open);
    assert_eq!(app.provider_key.provider, "custom-provider");
    let screen = screen(&mut app);
    assert!(
        screen.contains(&format!("{CUSTOM} requires CUSTOM_API_KEY")),
        "{screen}"
    );
    assert!(screen.contains(provider_key::PLACEHOLDER), "{screen}");
    assert!(screen.contains(provider_key::HINT), "{screen}");
    assert!(screen.contains("Esc back"), "{screen}");
}

#[test]
fn picking_the_active_model_missing_its_key_asks_too() {
    let mut runtime = runtime(true);
    runtime["runtime"]["config"]["activeModel"]["alias"] = json!("glm-5.3");
    runtime["runtime"]["config"]["activeModelPinned"] = json!(true);
    let mut app = App::default();
    vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime);
    model_picker::open(&mut app, &stub());

    model_picker::select(&mut app, &stub(), Scope::Saved);

    assert_eq!(app.focus(), Focus::ProviderKey);
}

#[test]
fn picking_a_model_with_its_key_goes_straight_to_the_thinking_picker() {
    let mut app = picker_on(1);

    model_picker::select(&mut app, &stub(), Scope::Saved);

    assert!(!app.provider_key.open);
    assert!(app.thinking_picker.open);
}

#[test]
fn the_typed_key_is_masked() {
    let mut app = prompt();

    type_text(&mut app, "test-key");

    assert_eq!(app.provider_key.field.text, "test-key");
    let screen = screen(&mut app);
    assert!(!screen.contains("test-key"), "{screen}");
    assert!(screen.contains("••••••••"), "{screen}");
}

#[test]
fn esc_stores_nothing_and_returns_to_the_picker() {
    let mut app = prompt();
    type_text(&mut app, "test-key");

    press(&mut app, KeyCode::Esc);

    assert!(!app.provider_key.open);
    assert_eq!(app.provider_key.field.text, "", "the key is dropped");
    assert_eq!(app.focus(), Focus::ModelPicker);
    assert_eq!(
        model_picker::selected_alias(&app).as_deref(),
        Some("glm-5.3")
    );
    assert_eq!(app.model_picker.current_model, "medium");
}

#[tokio::test]
async fn enter_on_an_empty_input_sends_nothing() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = prompt();
    type_text(&mut app, "  ");

    provider_key::handle_key(&mut app, &client, key(KeyCode::Enter));

    assert!(app.provider_key.open && !app.provider_key.saving);
    let sent = tokio::time::timeout(Duration::from_millis(50), frames.recv()).await;
    assert!(sent.is_err(), "nothing is sent");
}

#[tokio::test]
async fn enter_stores_the_key_for_the_session_folder() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = prompt();
    provider_key::paste(&mut app, "test-key\nignored");

    provider_key::handle_key(&mut app, &client, key(KeyCode::Enter));

    assert!(app.provider_key.saving);
    let frame = frames.recv().await.expect("a request");
    assert_eq!(frame["method"], "setup/store-credential");
    assert_eq!(
        frame["params"],
        json!({"provider": "custom-provider", "apiKey": "test-key", "customDomain": false, "cwd": "/work"})
    );
}

#[test]
fn a_stored_key_refreshes_the_models_and_continues_the_pick() {
    let mut app = prompt();
    let event = stored(&app, Ok(()), Some(config(false)));

    provider_key::apply_event(&mut app, &stub(), event);

    assert!(!app.provider_key.open);
    assert!(!app.model_picker.open);
    assert_eq!(app.model_picker.models[1].missing_api_key, None);
    assert!(app.thinking_picker.open);
    let pick = app.thinking_picker.model_pick.clone().expect("the pick");
    assert_eq!(pick.target, "glm-5.3");
    assert_eq!(app.thinking_picker.levels, vec!["off", "high"]);
}

#[test]
fn an_answer_for_a_closed_prompt_does_not_settle_the_reopened_one() {
    let mut app = prompt();
    let earlier = stored(&app, Ok(()), None);
    press(&mut app, KeyCode::Esc);
    model_picker::select(&mut app, &stub(), Scope::Saved);
    assert!(app.provider_key.open);

    provider_key::apply_event(&mut app, &stub(), earlier);

    assert!(app.provider_key.open);
    assert!(!app.thinking_picker.open);
}

#[test]
fn a_failed_save_shows_why_and_keeps_the_model() {
    let mut app = prompt();
    app.provider_key.saving = true;
    let event = stored(&app, Err("no keyring".into()), None);

    provider_key::apply_event(&mut app, &stub(), event);

    assert!(app.provider_key.open && !app.provider_key.saving);
    assert!(!app.thinking_picker.open);
    assert_eq!(app.model_picker.current_model, "medium");
    let screen = screen(&mut app);
    assert!(
        screen.contains("Couldn't save the key: no keyring"),
        "{screen}"
    );
}

#[test]
fn an_answer_after_esc_only_refreshes_the_models() {
    let mut app = prompt();
    let event = stored(&app, Ok(()), Some(config(false)));
    provider_key::close(&mut app);

    provider_key::apply_event(&mut app, &stub(), event);

    assert!(!app.thinking_picker.open);
    assert!(app.model_picker.open);
    assert_eq!(app.model_picker.models[1].missing_api_key, None);
}

fn fail_turn(app: &mut App) {
    let error = json!({"code": "invalid_api_key", "message": "Invalid API key"});
    notify(
        app,
        notification::TURN_COMPLETED,
        json!({"turn": {"status": "failed", "error": error}}),
    );
}

fn on_active(missing: bool) -> App {
    let mut runtime = runtime(missing);
    runtime["runtime"]["config"]["activeModel"]["alias"] = json!("glm-5.3");
    let mut app = App::default();
    vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime);
    app.set_status(vibe_rs::app::Status::Generating {
        since: vibe_rs::clock::now(),
    });
    app
}

#[test]
fn a_turn_failing_on_the_missing_key_keeps_the_error_and_asks_for_it() {
    let mut app = on_active(true);

    fail_turn(&mut app);

    assert_eq!(app.focus(), Focus::ProviderKey);
    assert_eq!(app.provider_key.then, Then::Chat);
    let screen = screen(&mut app);
    assert!(screen.contains("Invalid API key"), "{screen}");
    assert!(screen.contains("Esc cancel"), "{screen}");
    press(&mut app, KeyCode::Esc);
    assert_eq!(app.focus(), Focus::Composer);
}

#[test]
fn a_saved_key_after_a_failed_turn_returns_to_the_chat() {
    let mut app = on_active(true);
    fail_turn(&mut app);
    let event = stored(&app, Ok(()), Some(config(false)));

    provider_key::apply_event(&mut app, &stub(), event);

    assert_eq!(app.focus(), Focus::Composer);
    assert!(!app.thinking_picker.open);
    let screen = screen(&mut app);
    assert!(screen.contains(provider_key::SAVED_RESEND), "{screen}");
}

#[test]
fn an_invalid_key_on_a_model_with_its_key_asks_nothing() {
    let mut app = on_active(false);

    fail_turn(&mut app);

    assert!(!app.provider_key.open);
}
