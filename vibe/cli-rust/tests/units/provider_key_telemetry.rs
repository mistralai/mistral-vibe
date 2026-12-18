//! `vibe.api_key.opened` and `vibe.api_key.done` for the missing-provider-key prompt.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::config_write::Scope;
use vibe_rs::model_picker;
use vibe_rs::provider_key::{self, Event};
use vibe_rs::server::notification;
use vibe_rs::telemetry::{self, event, TelemetryEvent};

use crate::support::{notify, press, stub, type_text};

const SECRET: &str = "test-key";
const PROVIDER: &str = "custom-provider";
const ENV_VAR: &str = "CUSTOM_API_KEY";

fn runtime(active: &str) -> Value {
    json!({"runtime": {"config": {
        "activeModel": {"alias": active, "thinking": "off"},
        "defaultModelAlias": "medium",
        "models": [
            {"alias": "medium", "thinking": "off", "thinkingLevels": ["off", "low"]},
            {"alias": "glm-5.3", "displayName": "GLM 5.3", "thinking": "high",
             "thinkingLevels": ["off", "high"],
             "missingApiKey": {"provider": PROVIDER, "envVar": ENV_VAR}},
            {"alias": "legacy", "missingApiKey": null}
        ]
    }}})
}

fn watch(app: &mut App) -> mpsc::Receiver<TelemetryEvent> {
    let (tx, rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);
    rx
}

/// The prompt opened by picking GLM 5.3 in `/model`, with the events recorded since the pick.
fn prompt() -> (App, mpsc::Receiver<TelemetryEvent>) {
    let mut app = App::default();
    app.session.cwd = Some("/work".into());
    vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime("medium"));
    model_picker::open(&mut app, &stub());
    app.model_picker.list.highlight(5);
    let rx = watch(&mut app);
    model_picker::select(&mut app, &stub(), Scope::Saved);
    (app, rx)
}

fn answer(app: &mut App, outcome: Result<(), String>, error_type: Option<&'static str>) {
    let event = Event {
        prompt_id: app.provider_key.prompt_id.clone(),
        outcome,
        error_type,
        config: None,
        cli_auth_mechanism: None,
    };
    provider_key::apply_event(app, &stub(), event);
}

/// The `vibe.api_key.*` events recorded so far, as names and properties.
fn drain(rx: &mut mpsc::Receiver<TelemetryEvent>) -> Vec<(&'static str, Value)> {
    std::iter::from_fn(|| rx.try_recv().ok())
        .filter(|recorded| recorded.name.starts_with("vibe.api_key."))
        .map(|recorded| (recorded.name, json!(recorded.properties)))
        .collect()
}

fn names(events: &[(&'static str, Value)]) -> Vec<&'static str> {
    events.iter().map(|(name, _)| *name).collect()
}

fn assert_private(events: &[(&'static str, Value)]) {
    for (_, properties) in events {
        let text = properties.to_string();
        for private in [SECRET, PROVIDER, ENV_VAR, "disk full"] {
            assert!(!text.contains(private), "{private} in {text}");
        }
        assert!(properties.get("provider").is_none());
    }
}

#[test]
fn picking_a_model_missing_its_key_records_opened_with_the_base_properties() {
    let (_, mut rx) = prompt();
    let recorded = drain(&mut rx);

    assert_eq!(names(&recorded), [event::API_KEY_OPENED]);
    let opened = &recorded[0].1;
    assert_eq!(opened["trigger"], "model_picker");
    assert_eq!(opened["source"], "session");
    assert_eq!(opened["host_kind"], "local");
    assert!(uuid::Uuid::parse_str(opened["prompt_id"].as_str().unwrap()).is_ok());
    assert!(opened.get("status").is_none());
}

#[test]
fn each_opening_gets_a_new_prompt_id() {
    let (_, mut first) = prompt();
    let (_, mut second) = prompt();

    assert_ne!(
        drain(&mut first)[0].1["prompt_id"],
        drain(&mut second)[0].1["prompt_id"]
    );
}

#[test]
fn esc_records_cancelled_with_no_failed_save() {
    let (mut app, mut rx) = prompt();
    type_text(&mut app, SECRET);

    press(&mut app, KeyCode::Esc);
    let recorded = drain(&mut rx);

    assert_eq!(
        names(&recorded),
        [event::API_KEY_OPENED, event::API_KEY_DONE]
    );
    let done = &recorded[1].1;
    assert_eq!(done["status"], "cancelled");
    assert_eq!(done["failed_saves"], 0);
    assert_eq!(done["prompt_id"], recorded[0].1["prompt_id"]);
    assert_eq!(done["trigger"], "model_picker");
    assert_eq!(done["host_kind"], "local");
    assert!(done.get("error_type").is_none());
    assert_private(&recorded);
}

#[test]
fn an_empty_save_is_not_an_attempt() {
    let (mut app, mut rx) = prompt();

    press(&mut app, KeyCode::Enter);
    press(&mut app, KeyCode::Esc);
    let recorded = drain(&mut rx);

    assert_eq!(
        names(&recorded),
        [event::API_KEY_OPENED, event::API_KEY_DONE]
    );
    assert_eq!(recorded[1].1["status"], "cancelled");
    assert_eq!(recorded[1].1["failed_saves"], 0);
}

#[test]
fn a_saved_key_records_success_once() {
    let (mut app, mut rx) = prompt();

    answer(&mut app, Ok(()), None);
    answer(&mut app, Ok(()), None);
    let recorded = drain(&mut rx);

    assert_eq!(
        names(&recorded),
        [event::API_KEY_OPENED, event::API_KEY_DONE]
    );
    assert_eq!(recorded[1].1["status"], "success");
    assert_eq!(recorded[1].1["failed_saves"], 0);
    assert!(recorded[1].1.get("error_type").is_none());
}

#[test]
fn a_failed_save_keeps_the_prompt_open_and_closing_records_error() {
    let (mut app, mut rx) = prompt();

    answer(
        &mut app,
        Err(format!("disk full: {SECRET}")),
        Some("save_error"),
    );
    assert!(app.provider_key.open);
    assert_eq!(names(&drain(&mut rx)), [event::API_KEY_OPENED]);
    answer(&mut app, Err("disk full".into()), Some("request_failed"));
    press(&mut app, KeyCode::Esc);
    let recorded = drain(&mut rx);

    assert_eq!(names(&recorded), [event::API_KEY_DONE]);
    let done = &recorded[0].1;
    assert_eq!(done["status"], "error");
    assert_eq!(done["failed_saves"], 2);
    assert_eq!(done["error_type"], "request_failed");
    assert_private(&recorded);
}

#[test]
fn a_success_after_a_failed_save_counts_the_failure() {
    let (mut app, mut rx) = prompt();

    answer(&mut app, Err("disk full".into()), Some("save_error"));
    answer(&mut app, Ok(()), None);
    let done = &drain(&mut rx)[1].1;

    assert_eq!(done["status"], "success");
    assert_eq!(done["failed_saves"], 1);
    assert_eq!(done["error_type"], "save_error");
}

#[test]
fn an_answer_after_cancel_does_not_record_a_second_done() {
    let (mut app, mut rx) = prompt();
    let prompt_id = app.provider_key.prompt_id.clone();
    press(&mut app, KeyCode::Esc);

    let event = Event {
        prompt_id,
        outcome: Ok(()),
        error_type: None,
        config: None,
        cli_auth_mechanism: None,
    };
    provider_key::apply_event(&mut app, &stub(), event);
    let recorded = drain(&mut rx);

    assert_eq!(
        names(&recorded),
        [event::API_KEY_OPENED, event::API_KEY_DONE]
    );
    assert_eq!(recorded[1].1["status"], "cancelled");
}

#[test]
fn a_turn_failing_on_the_missing_key_records_the_failed_turn_trigger() {
    let mut app = App::default();
    vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime("glm-5.3"));
    app.set_status(vibe_rs::app::Status::Generating {
        since: vibe_rs::clock::now(),
    });
    let mut rx = watch(&mut app);

    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn": {"status": "failed", "error": {"code": "invalid_api_key", "message": "Invalid API key"}}}),
    );
    press(&mut app, KeyCode::Esc);
    let recorded = drain(&mut rx);

    assert_eq!(
        names(&recorded),
        [event::API_KEY_OPENED, event::API_KEY_DONE]
    );
    assert_eq!(recorded[0].1["trigger"], "failed_turn");
    assert_eq!(recorded[1].1["trigger"], "failed_turn");
    assert_private(&recorded);
}
