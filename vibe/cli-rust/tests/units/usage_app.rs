//! The `/usage` app's plan note, its line before an account is cached, its reason when there is no budget, and the statistics it shares with `/status`.

use serde_json::{json, Value};
use vibe_rs::app::App;
use vibe_rs::post_ready::AccountReads;
use vibe_rs::usage_app::{agent_statistics, budget_note, no_budget_reason, pending_text, Stat};

use crate::support::{render, rows};

#[test]
fn the_note_gives_the_reset_date_and_what_happens_past_the_allowance() {
    for (budget, expected) in [
        (
            json!({ "usagePercentage": 42.4, "resetAt": "2026-12-01T00:00:00Z" }),
            "Resets on 1 Dec 2026 · Pay-as-you-go off: Vibe Code pauses at 100%",
        ),
        (
            json!({ "usagePercentage": 12.0, "resetAt": "next month" }),
            "Pay-as-you-go off: Vibe Code pauses at 100%",
        ),
        (
            json!({ "usagePercentage": 100.0, "resetAt": "2026-12-01T00:00:00Z" }),
            "Resets on 1 Dec 2026 · Vibe Code is paused until it resets",
        ),
        (
            json!({ "usagePercentage": 117.0, "resetAt": "2026-12-01T00:00:00Z", "paygEnabled": true }),
            "Resets on 1 Dec 2026 · Pay-as-you-go on: usage past 100% is billed",
        ),
    ] {
        assert_eq!(
            budget_note(&json!({ "budget": budget })),
            expected,
            "{budget}"
        );
    }
}

#[test]
fn an_account_without_a_budget_says_why() {
    for (account, expected) in [
        (
            json!({ "status": "ready", "plan": { "kind": "api", "name": "workspace" } }),
            "Your API key is billed per use, so there is no Vibe plan usage to show.",
        ),
        (
            json!({ "status": "missing_key" }),
            "Sign in to Mistral to see your Vibe plan usage.",
        ),
        (
            json!({ "status": "unauthorized" }),
            "Sign in to Mistral to see your Vibe plan usage.",
        ),
        (
            json!({ "status": "unavailable" }),
            "No Vibe plan usage to show. It needs a Vibe plan and a Mistral model.",
        ),
        (
            json!({ "status": "ready", "plan": { "kind": "chat", "name": "TEAM", "title": "Team" } }),
            "Couldn't read your Team plan usage. Your admin can see it.",
        ),
        (
            json!({ "status": "ready", "plan": { "kind": "chat", "name": "team" } }),
            "Couldn't read your Team plan usage. Your admin can see it.",
        ),
        (
            json!({ "status": "ready", "plan": { "kind": "chat", "name": "INDIVIDUAL", "title": "Pro" } }),
            "Couldn't read your Vibe plan usage. Try again in a moment.",
        ),
        (
            json!({ "status": "unavailable", "plan": { "kind": "mistral_code", "name": "X" } }),
            "Codestral keys have no Vibe plan usage to show.",
        ),
        (
            json!({ "status": "unavailable", "plan": { "kind": "chat", "name": "TEAM", "title": "Team" } }),
            "Vibe plan usage only counts Mistral models. Switch to a Mistral model to see it.",
        ),
    ] {
        assert_eq!(no_budget_reason(&account), expected, "{account}");
    }
}

#[test]
fn the_statistics_carry_the_cached_share_of_prompt_and_last_turn_tokens() {
    let mut app = App::default();
    let stats = &mut app.session.stats;
    stats.steps = 3;
    stats.session_prompt_tokens = 12_000;
    stats.session_cached_tokens = 2_000;
    stats.session_completion_tokens = 500;
    stats.last_turn_prompt_tokens = 4_000;
    stats.last_turn_completion_tokens = 100;
    stats.last_turn_cached_tokens = 1_000;

    let rows = agent_statistics(&app).map(|(label, stat)| match stat {
        Stat::Count { tokens, cached } => (label, tokens, cached),
        Stat::Cost(_) => (label, 0, 0),
    });

    assert_eq!(
        rows,
        [
            ("Steps", 3, 0),
            ("Session Prompt Tokens", 12_000, 2_000),
            ("Session Completion Tokens", 500, 0),
            ("Session Total LLM Tokens", 12_500, 0),
            ("Last Turn Tokens", 4_100, 1_000),
            ("Cost", 0, 0),
        ]
    );
}

#[test]
fn without_a_cached_account_the_line_says_whether_a_read_is_pending() {
    let mut app = App::default();
    app.session.startup_config.active_model = "mistral-medium-3.5".into();
    assert_eq!(pending_text(&app), "No active session.");

    app.session.session_id = Some("session-1".into());
    assert_eq!(
        pending_text(&app),
        "Couldn't read your Vibe plan usage. Try again in a moment."
    );

    app.whoami.ask("mistral-medium-3.5".into());
    assert_eq!(pending_text(&app), "Reading your Vibe plan usage…");
}

#[test]
fn a_reason_wider_than_the_box_wraps_onto_the_gauge_note_row() {
    let mut app = App::default();
    app.session.startup_config.active_model = "mistral-medium-3.5".into();
    let account =
        json!({ "status": "unavailable", "plan": { "kind": "chat", "name": "INDIVIDUAL" } });
    let reads = AccountReads {
        identity: Value::Null,
        account,
        auth: None,
    };
    app.whoami.store("mistral-medium-3.5".into(), reads);

    let screen = rows(&render(80, 24, |frame| {
        vibe_rs::ui::usage_app::draw(&mut app, frame, frame.area())
    }));

    let at = screen
        .iter()
        .position(|row| row.contains("Switch to a Mistral model to see"))
        .unwrap_or_else(|| panic!("{screen:#?}"));
    let next = screen[at + 1].trim_matches(|c: char| c.is_whitespace() || c == '│');
    assert_eq!(next, "it.", "{screen:#?}");
}
