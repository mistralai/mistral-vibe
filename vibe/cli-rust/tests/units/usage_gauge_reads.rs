//! The usage gauge's account reads: keyed on the model without its thinking level, stored under the model asked for, and kept through a billing miss.

use std::time::Instant;

use serde_json::{json, Value};
use vibe_rs::app::App;
use vibe_rs::post_ready::AccountReads;
use vibe_rs::ui::footer_gauge::Usage;
use vibe_rs::usage_gauge::{self, AccountRead};

fn reads(budget: Value) -> AccountReads {
    AccountReads {
        identity: Value::Null,
        account: json!({ "status": "ready", "plan": { "kind": "chat" }, "budget": budget }),
        auth: None,
    }
}

fn on(model: &str) -> App {
    let mut app = App::default();
    app.session.startup_config.active_model = model.into();
    app
}

fn forty() -> Option<Usage> {
    Some(Usage {
        percent: 40.0,
        payg: false,
    })
}

#[test]
fn the_account_is_keyed_on_the_model_without_its_thinking_level() {
    let mut app = on("mistral-medium-3.5[medium]");
    assert_eq!(usage_gauge::account_model(&app), "mistral-medium-3.5");
    app.whoami.store(
        "mistral-medium-3.5".into(),
        reads(json!({ "usagePercentage": 40.0 })),
    );

    app.session.startup_config.active_model = "mistral-medium-3.5[high]".into();

    assert_eq!(usage_gauge::footer_usage(&app), forty(), "the gauge stays");
    assert!(app.whoami.asked_for("mistral-medium-3.5"), "no re-read");
}

#[test]
fn an_answer_lands_under_the_model_it_was_asked_for_not_the_one_switched_to() {
    let mut app = on("mistral-medium-3.5[medium]");
    app.whoami.ask("mistral-medium-3.5".into());
    app.session.startup_config.active_model = "local-model[off]".into();

    app.whoami.store(
        "mistral-medium-3.5".into(),
        reads(json!({ "usagePercentage": 40.0 })),
    );

    assert_eq!(usage_gauge::footer_usage(&app), None);
    assert!(app.whoami.hit("local-model").is_none());
}

#[test]
fn an_answer_for_a_superseded_ask_is_dropped() {
    let mut app = on("local-model[off]");
    app.whoami.ask("mistral-medium-3.5".into());
    app.whoami.ask("local-model".into());

    app.whoami.store(
        "mistral-medium-3.5".into(),
        reads(json!({ "usagePercentage": 40.0 })),
    );

    assert!(app.whoami.hit("mistral-medium-3.5").is_none());
}

#[test]
fn a_re_read_replaces_the_usage_only_when_it_carries_a_budget() {
    for (case, stored, reread) in [
        ("without a budget keeps it", 40.0, Some(reads(Value::Null))),
        (
            "with a budget replaces it",
            10.0,
            Some(reads(json!({ "usagePercentage": 40.0 }))),
        ),
        ("a failed re-read keeps it and its ask", 40.0, None),
    ] {
        let mut app = on("mistral-medium-3.5[medium]");
        app.whoami.store(
            "mistral-medium-3.5".into(),
            reads(json!({ "usagePercentage": stored })),
        );

        let model = "mistral-medium-3.5".into();
        usage_gauge::apply(
            &mut app,
            AccountRead {
                model,
                reads: reread,
            },
        );

        assert!(app.whoami.asked_for("mistral-medium-3.5"), "{case}");
        assert_eq!(usage_gauge::footer_usage(&app), forty(), "{case}");
    }
}

#[test]
fn a_failed_read_for_a_new_model_is_asked_again_after_a_short_delay() {
    let mut app = on("mistral-medium-3.5[medium]");
    app.whoami.store(
        "mistral-medium-3.5".into(),
        reads(json!({ "usagePercentage": 40.0 })),
    );
    app.session.startup_config.active_model = "mistral-large-3[medium]".into();
    app.whoami
        .mark_read(Instant::now(), "mistral-large-3".into());

    usage_gauge::apply(
        &mut app,
        AccountRead {
            model: "mistral-large-3".into(),
            reads: None,
        },
    );

    assert!(
        !app.whoami.asked_for("mistral-large-3"),
        "the next frame may ask again"
    );
    assert!(app.whoami.failed_at().is_some(), "after a short delay");
    assert!(
        app.whoami.hit("mistral-medium-3.5").is_some(),
        "the last reads stay"
    );
}

#[test]
fn a_re_read_preserves_cached_auth_on_miss_and_refreshes_on_model_switch() {
    let process_env = json!({
        "authKind": "api_key",
        "apiKeyEnvVar": "MISTRAL_API_KEY",
        "sources": [{"kind": "process_env", "state": "in_use"}],
    });
    let keyring = json!({
        "authKind": "api_key",
        "apiKeyEnvVar": "MISTRAL_API_KEY",
        "sources": [{"kind": "os_keyring", "state": "in_use"}],
    });
    let switch_account = json!({
        "status": "ready",
        "plan": { "kind": "chat" },
        "planOffer": { "kind": "switch_api_key", "url": "https://example.test/key" },
        "budget": { "usagePercentage": 40.0 },
    });

    let mut app = on("mistral-medium-3.5[medium]");
    assert!(usage_gauge::needs_auth_read(&app, "mistral-medium-3.5"));

    app.whoami.store(
        "mistral-medium-3.5".into(),
        AccountReads {
            identity: Value::Null,
            account: switch_account.clone(),
            auth: Some(process_env.clone()),
        },
    );
    assert!(
        !usage_gauge::needs_auth_read(&app, "mistral-medium-3.5"),
        "cached auth skips re-reading providerAuth/read on the same model"
    );
    assert!(
        usage_gauge::needs_auth_read(&app, "mistral-large-3"),
        "a model switch still reads providerAuth/read"
    );

    // Same-model refresh without auth (skipped or transient failure) keeps cached auth.
    usage_gauge::apply(
        &mut app,
        AccountRead {
            model: "mistral-medium-3.5".into(),
            reads: Some(AccountReads {
                identity: Value::Null,
                account: switch_account.clone(),
                auth: None,
            }),
        },
    );
    assert_eq!(
        app.whoami
            .hit("mistral-medium-3.5")
            .and_then(|r| r.auth.as_ref()),
        Some(&process_env),
        "previous auth stays cached when re-read returns None"
    );
    assert!(
        vibe_rs::startup::banners::switch_key_offer(&app)
            .unwrap()
            .contains("from your shell environment"),
        "live banner keeps the shell-override explanation"
    );

    // Same-model refresh carrying a new auth value replaces the cached auth.
    usage_gauge::apply(
        &mut app,
        AccountRead {
            model: "mistral-medium-3.5".into(),
            reads: Some(AccountReads {
                identity: Value::Null,
                account: switch_account.clone(),
                auth: Some(keyring.clone()),
            }),
        },
    );
    assert_eq!(
        app.whoami
            .hit("mistral-medium-3.5")
            .and_then(|r| r.auth.as_ref()),
        Some(&keyring)
    );

    // Model switch does not inherit the previous model's auth when its read has None.
    app.session.startup_config.active_model = "mistral-large-3[medium]".into();
    app.whoami
        .mark_read(Instant::now(), "mistral-large-3".into());
    usage_gauge::apply(
        &mut app,
        AccountRead {
            model: "mistral-large-3".into(),
            reads: Some(AccountReads {
                identity: Value::Null,
                account: switch_account,
                auth: None,
            }),
        },
    );
    assert_eq!(
        app.whoami
            .hit("mistral-large-3")
            .and_then(|r| r.auth.as_ref()),
        None,
        "stale auth from another model must not carry over"
    );
    assert!(usage_gauge::needs_auth_read(&app, "mistral-large-3"));
}
