//! `/model` lists plan-locked models in their own group; the client-e2e `model_locked_*` scenarios cover the rest.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::model_picker::{self, Row};
use vibe_rs::post_ready::AccountReads;
use vibe_rs::telemetry::{self, event};

use crate::support::{key, render, rows as screen_rows, stub};

fn runtime() -> Value {
    json!({"runtime": {"config": {
        "activeModel": {"alias": "medium"},
        "defaultModelAlias": "medium",
        "models": [
            {"alias": "large", "displayName": "Large", "requires": {"kind": "higher_plan"}},
            {"alias": "medium", "displayName": "Medium"},
            {"alias": "glm-5.3", "displayName": "GLM 5.3",
             "missingApiKey": {"provider": "custom-provider", "envVar": "CUSTOM_API_KEY"}}
        ]
    }}})
}

/// A Free account read, offered the upgrade.
fn store_offer(app: &mut App) {
    let reads = AccountReads {
        identity: Value::Null,
        account: json!({"planOffer": {"kind": "upgrade_to_pro", "url": "about:plans"}}),
        auth: None,
    };
    app.whoami.store("medium".to_owned(), reads);
}

/// The picker open, after the account read when `read` is set.
fn open(read: bool) -> App {
    let mut app = App::default();
    app.session.startup_config.active_model = "medium".to_owned();
    if read {
        store_offer(&mut app);
    }
    vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime());
    model_picker::open(&mut app, &stub());
    app
}

fn picker() -> App {
    open(true)
}

/// Highlight the first locked row.
fn highlight_locked(app: &mut App) {
    let locked = model_picker::rows(app)
        .iter()
        .position(|row| *row == Row::Locked(0));
    app.model_picker
        .list
        .highlight(locked.expect("a locked row"));
}

/// The `vibe.upsell.rendered` models recorded so far.
fn rendered_models(rx: &mut mpsc::Receiver<telemetry::TelemetryEvent>) -> Vec<Value> {
    std::iter::from_fn(|| rx.try_recv().ok())
        .filter(|recorded| recorded.name == event::UPSELL_RENDERED)
        .map(|recorded| json!(recorded.properties)["model"].clone())
        .collect()
}

#[test]
fn locked_models_come_after_the_usable_ones_and_before_those_missing_a_key() {
    let app = picker();
    assert_eq!(
        model_picker::rows(&app),
        vec![
            Row::Default,
            Row::Model(0),
            Row::Gap,
            Row::UpgradeToUse,
            Row::Locked(0),
            Row::Gap,
            Row::NeedsApiKey,
            Row::Model(1),
        ]
    );
}

#[test]
fn a_search_keeps_locked_matches_under_their_heading() {
    let mut app = picker();
    for ch in "/l".chars() {
        assert!(model_picker::handle_search_key(
            &mut app,
            &key(KeyCode::Char(ch))
        ));
    }
    // "l" matches Default, Large and GLM 5.3, not Medium.
    assert_eq!(
        model_picker::rows(&app),
        vec![
            Row::Default,
            Row::Gap,
            Row::UpgradeToUse,
            Row::Locked(0),
            Row::Gap,
            Row::NeedsApiKey,
            Row::Model(1),
        ]
    );
}

#[test]
fn an_offer_read_under_the_open_picker_keeps_the_highlighted_model_and_counts_the_link() {
    let mut app = open(false);
    let missing_key = model_picker::rows(&app)
        .iter()
        .position(|row| *row == Row::Model(1));
    app.model_picker
        .list
        .highlight(missing_key.expect("the model missing its key"));
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);

    model_picker::list_changed(&mut app, store_offer);

    assert_eq!(
        model_picker::selected_alias(&app).as_deref(),
        Some("glm-5.3")
    );
    let rendered: Vec<_> = std::iter::from_fn(|| rx.try_recv().ok())
        .filter(|recorded| recorded.name == event::UPSELL_RENDERED)
        .map(|recorded| json!(recorded.properties))
        .collect();
    assert_eq!(
        rendered,
        [json!({"source": "code_model_upgrade", "model": "large", "surface": "cli"})]
    );
}

#[test]
fn a_highlighted_locked_model_that_leaves_the_list_hands_the_cursor_to_the_current_choice() {
    let mut app = picker();
    highlight_locked(&mut app);

    let no_offer = AccountReads {
        identity: Value::Null,
        account: json!({"planOffer": null}),
        auth: None,
    };
    model_picker::list_changed(&mut app, |app| {
        app.whoami.store("medium".to_owned(), no_offer)
    });

    // Unpinned, so the current choice is Default, not the row that slid into the locked one's place.
    assert_eq!(
        model_picker::selected_alias(&app).as_deref(),
        Some(model_picker::UNPINNED_ACTIVE_MODEL)
    );
}

#[test]
fn a_locked_model_listed_while_the_picker_is_open_is_counted_once() {
    let mut app = App::default();
    app.session.startup_config.active_model = "medium".to_owned();
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);
    store_offer(&mut app);
    vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime());
    model_picker::open(&mut app, &stub());
    assert_eq!(rendered_models(&mut rx), [json!("large")]);

    let mut more = runtime();
    more["runtime"]["config"]["models"]
        .as_array_mut()
        .expect("models")
        .push(json!({"alias": "xl", "displayName": "XL", "requires": {"kind": "higher_plan"}}));
    vibe_rs::event_handler::apply_runtime_value(&mut app, &more);
    vibe_rs::event_handler::apply_runtime_value(&mut app, &more);
    assert_eq!(rendered_models(&mut rx), [json!("xl")]);

    model_picker::open(&mut app, &stub());
    assert_eq!(rendered_models(&mut rx), [json!("large"), json!("xl")]);
}

#[test]
fn a_box_too_short_for_the_note_still_draws_the_picker() {
    let mut app = picker();
    highlight_locked(&mut app);
    app.model_picker.opened_upgrade = Some("large".to_owned());
    assert_eq!(
        model_picker::note(&app).as_deref(),
        Some(model_picker::OPENING_NOTE)
    );

    let screen = screen_rows(&render(40, 14, |frame| app.draw(frame))).join("\n");

    assert!(screen.contains("Select Model"), "{screen}");
    assert!(!screen.contains("Opening the Vibe Pro"), "{screen}");
}
