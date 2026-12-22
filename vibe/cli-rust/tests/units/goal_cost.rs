//! A goal's estimated cost: compact amounts, basis notes, rows, notices, panel and lenient parsing.

use serde_json::{json, Value};
use vibe_rs::app::App;
use vibe_rs::goal::{self, format, Panel};
use vibe_rs::server::{GoalCost, NoticeDetail, PublicGoal};

use crate::support::{render, rows};

fn cost(amount: f64, partial: bool) -> GoalCost {
    serde_json::from_value(json!({"amountUsd": amount, "isPartial": partial})).unwrap()
}

fn goal(status: &str, cost: Value) -> PublicGoal {
    let mut value = json!({
        "goalId": "goal-1", "revision": 3, "objective": "Ship it", "status": status,
        "tokenBudget": 50000, "tokensUsed": 12500, "timeUsedSeconds": 240,
    });
    if !cost.is_null() {
        value["cost"] = cost;
    }
    serde_json::from_value(value).unwrap()
}

fn mixed() -> Value {
    json!({
        "amountUsd": 1.42, "isPartial": true,
        "models": [
            {"model": "Claude Opus 5.5", "amountUsd": 1.3},
            {"model": "Mistral Large 4", "amountUsd": 0.12},
            {"model": "GLM 5.3", "amountUsd": null},
        ],
    })
}

#[test]
fn amounts_are_compact_dollars() {
    let compact = |amount| format::cost_compact(&cost(amount, false));
    assert_eq!(compact(0.0), "$0.00");
    assert_eq!(compact(-0.0), "$0.00");
    assert_eq!(compact(0.0001), "~$0.01");
    assert_eq!(compact(0.0099), "~$0.01");
    assert_eq!(compact(0.01), "$0.01");
    assert_eq!(compact(1.424), "$1.42");
    assert_eq!(compact(1.426), "$1.43");
    assert_eq!(compact(12.3), "$12.30");
    assert_eq!(compact(1234.56), "$1234.56");
}

#[test]
fn only_a_partial_estimate_is_approximate() {
    assert_eq!(format::cost_compact(&cost(1.42, true)), "~$1.42");
    assert_eq!(format::cost_compact(&cost(0.004, true)), "~$0.01");
    assert_eq!(format::cost_compact(&cost(0.0, true)), "~$0.00");
    let older: GoalCost =
        serde_json::from_value(json!({"amountUsd": 1.42, "excludesCachedTokens": true})).unwrap();
    assert_eq!(
        format::cost_compact(&older),
        "$1.42",
        "an older server's cached-token flag is ignored"
    );
}

#[test]
fn the_basis_note_says_what_the_estimate_counts() {
    let note = |partial| format::cost_basis_note(&cost(1.0, partial), false);
    assert_eq!(
        note(false),
        "Estimated from configured model rates (input, cached input, output)."
    );
    assert_eq!(
        note(true),
        "Partial estimate from configured model rates. Excludes unpriced models."
    );
    let partial: GoalCost = serde_json::from_value(mixed()).unwrap();
    assert_eq!(
        format::cost_basis_note(&partial, false),
        "Partial estimate from configured model rates. Excludes unpriced models: GLM 5.3."
    );
}

#[test]
fn a_cost_budget_warns_that_it_does_not_count_unpriced_models() {
    let partial: GoalCost = serde_json::from_value(mixed()).unwrap();
    assert_eq!(
        format::cost_basis_note(&partial, true),
        "Partial estimate. The cost budget doesn't count unpriced models: GLM 5.3."
    );
    assert_eq!(
        format::cost_basis_note(&cost(1.0, true), true),
        "Partial estimate. The cost budget doesn't count unpriced models."
    );
    assert_eq!(
        format::cost_basis_note(&cost(1.0, false), true),
        "Estimated from configured model rates (input, cached input, output)."
    );

    let mut budgeted = goal("active", mixed());
    budgeted.cost_budget_usd = Some(2.0);
    assert!(format::cost_budget_misses_usage(&budgeted));
    assert!(!format::cost_budget_misses_usage(&goal("active", mixed())));
    let mut priced = goal("active", json!({"amountUsd": 1.0}));
    priced.cost_budget_usd = Some(2.0);
    assert!(!format::cost_budget_misses_usage(&priced));
}

#[test]
fn models_break_down_only_when_several_or_unpriced() {
    let partial: GoalCost = serde_json::from_value(mixed()).unwrap();
    assert_eq!(
        format::cost_model_lines(&partial),
        [
            "Claude Opus 5.5 $1.30",
            "Mistral Large 4 $0.12",
            "GLM 5.3 (unpriced)"
        ]
    );
    let single =
        json!({"amountUsd": 1.0, "models": [{"model": "Mistral Large 4", "amountUsd": 1.0}]});
    let single: GoalCost = serde_json::from_value(single).unwrap();
    assert!(format::cost_model_lines(&single).is_empty());
    let unpriced = json!({"amountUsd": 0.0, "isPartial": true, "models": [{"model": "GLM 5.3"}]});
    let unpriced: GoalCost = serde_json::from_value(unpriced).unwrap();
    assert_eq!(format::cost_model_lines(&unpriced), ["GLM 5.3 (unpriced)"]);
}

#[test]
fn the_goal_row_puts_the_cost_between_tokens_and_time() {
    let priced = json!({"amountUsd": 1.42});
    assert_eq!(
        format::row_detail(&goal("active", Value::Null)),
        "12.5K / 50K · 4m"
    );
    assert_eq!(
        format::row_detail(&goal("active", priced.clone())),
        "12.5K / 50K · $1.42 · 4m"
    );
    assert_eq!(
        format::row_detail(&goal("complete", Value::Null)),
        "complete · 12.5K · 4m"
    );
    assert_eq!(
        format::row_detail(&goal("complete", mixed())),
        "complete · 12.5K · ~$1.42 · 4m"
    );
    assert_eq!(format::row_detail(&goal("paused", priced)), "paused");
}

fn notice(event: &str, message: &str, cost: Value) -> String {
    let detail: NoticeDetail = serde_json::from_value(json!({
        "kind": "goal", "event": event, "objective": null, "continuation": 2,
        "tokensUsed": 12_500, "tokenBudget": 50_000, "timeUsedSeconds": 3_900, "cost": cost,
    }))
    .unwrap();
    format::notice_parts(&detail, message).2.join(" · ")
}

#[test]
fn notices_carry_the_cost_after_the_tokens() {
    let priced = json!({"amountUsd": 1.42});
    assert_eq!(
        notice("continued", "", priced.clone()),
        "Working on the goal · continuation 2 · 12.5K / 50K tokens",
        "the goal row already shows the live cost"
    );
    assert_eq!(
        notice("completed", "", priced.clone()),
        "Goal complete · 12.5K tokens · $1.42 · 1h05m"
    );
    for (vibe_plan, event, title) in [
        (true, "blocked", "Goal blocked"),
        (true, "budget_limited", "Goal stopped: budget reached"),
        (true, "usage_limited", "Goal stopped: out of usage"),
        (false, "usage_limited", "Goal stopped: no credit left"),
    ] {
        vibe_rs::usage_limit::set_vibe_plan(vibe_plan);
        assert_eq!(
            notice(event, title, priced.clone()),
            format!("{title} · 12.5K / 50K tokens · $1.42 · 1h05m")
        );
        assert_eq!(
            notice(event, title, Value::Null),
            format!("{title} · 12.5K / 50K tokens · 1h05m")
        );
    }
    assert_eq!(notice("paused", "Goal paused", priced), "Goal paused");
}

fn reason(event: &str, message: &str) -> Option<String> {
    let detail: NoticeDetail =
        serde_json::from_value(json!({"kind": "goal", "event": event})).unwrap();
    format::notice_reason(&detail, message)
}

#[test]
fn a_stop_reason_is_the_server_text_past_the_title() {
    assert_eq!(
        reason(
            "blocked",
            "Goal blocked: the turn failed: boom. Run /goal resume to try again."
        )
        .as_deref(),
        Some("The turn failed: boom. Run /goal resume to try again.")
    );
    assert_eq!(reason("blocked", "Goal blocked"), None);
    assert_eq!(
        reason("blocked", "Stopped by the host").as_deref(),
        Some("Stopped by the host")
    );
    assert_eq!(reason("budget_limited", "Goal budget reached"), None);
    assert_eq!(reason("completed", "Goal complete: Ship it"), None);
}

#[test]
fn a_goal_billing_stopped_is_out_of_usage_on_a_vibe_plan_only() {
    assert_eq!(
        vibe_rs::usage_limit::goal_stop_title_for(true),
        "Goal stopped: out of usage"
    );
    assert_eq!(
        vibe_rs::usage_limit::goal_stop_title_for(false),
        "Goal stopped: no credit left"
    );
}

#[test]
fn a_usage_stop_keeps_only_its_reason_under_either_title() {
    for vibe_plan in [true, false] {
        vibe_rs::usage_limit::set_vibe_plan(vibe_plan);
        for title in ["Goal stopped: out of usage", "Goal stopped: no credit left"] {
            assert_eq!(reason("usage_limited", title), None);
            assert_eq!(
                reason(
                    "usage_limited",
                    &format!("{title}: the turn failed: 402. Run /goal resume to try again.")
                )
                .as_deref(),
                Some("The turn failed: 402. Run /goal resume to try again.")
            );
        }
    }
    assert_eq!(
        reason(
            "usage_limited",
            "Goal stopped: no credit left: the turn failed: 402. Run /goal resume to try again."
        )
        .as_deref(),
        Some("The turn failed: 402. Run /goal resume to try again.")
    );
    assert_eq!(
        reason("blocked", "Goal stopped: no credit left").as_deref(),
        Some("Goal stopped: no credit left"),
        "only a usage stop reads the old title"
    );
}

#[test]
fn notices_without_a_cost_read_as_before() {
    assert_eq!(
        notice("continued", "", Value::Null),
        "Working on the goal · continuation 2 · 12.5K / 50K tokens"
    );
    assert_eq!(
        notice("completed", "", Value::Null),
        "Goal complete · 12.5K tokens · 1h05m"
    );
}

#[test]
fn a_missing_null_or_malformed_cost_reads_as_none() {
    assert_eq!(goal("active", Value::Null).cost, None);
    assert_eq!(goal("active", json!("free")).cost, None);
    assert_eq!(goal("active", json!({"isPartial": true})).cost, None);
    let mut value = serde_json::to_value(goal("active", Value::Null)).unwrap();
    value["cost"] = Value::Null;
    let parsed: PublicGoal = serde_json::from_value(value).unwrap();
    assert_eq!(parsed.cost, None);
    let detail: NoticeDetail =
        serde_json::from_value(json!({"kind": "goal", "cost": [1, 2]})).unwrap();
    assert!(detail.cost.is_none());
}

#[test]
fn absent_flags_and_models_default() {
    let parsed = goal(
        "active",
        json!({"amountUsd": 0.5, "models": [{"amountUsd": 1}, {"model": "M"}]}),
    );
    let cost = parsed.cost.expect("a cost");
    assert!(!cost.is_partial);
    assert_eq!(cost.models.len(), 1, "a model without its label is skipped");
    assert_eq!(cost.models[0].amount_usd, None);
}

#[test]
fn a_patch_updates_the_cost_in_place() {
    let mut app = App::default();
    app.goal.goal = Some(goal("active", mixed()));
    let op = json!({"op": "replace", "path": "/goal/cost/amountUsd", "value": 2.5});
    goal::track_patch(&mut app, &json!({"sessionId": "s", "patch": [op]}));
    let cost = app.goal.goal.and_then(|goal| goal.cost).expect("a cost");
    assert_eq!(format::cost_compact(&cost), "~$2.50");
    assert_eq!(cost.models.len(), 3);
}

#[test]
fn the_detail_panel_lists_the_cost_its_basis_and_models() {
    let mut app = App::default();
    app.goal.goal = Some(goal("active", mixed()));
    app.goal.panel = Some(Panel::Detail);
    let screen = rows(&render(80, 30, |frame| app.draw(frame))).join("\n");
    for text in [
        "Cost    ~$1.42",
        "Partial estimate from configured model rates. Excludes unpriced",
        "Claude Opus 5.5 $1.30",
        "GLM 5.3 (unpriced)",
        "Time    4m",
    ] {
        assert!(screen.contains(text), "{text:?} missing from\n{screen}");
    }
}

#[test]
fn the_cost_rows_render_in_short_and_narrow_terminals() {
    for width in [12, 40, 80] {
        for height in 1..=30 {
            let mut app = App::default();
            app.goal.goal = Some(goal("active", mixed()));
            app.goal.panel = Some(Panel::Detail);
            render(width, height, |frame| app.draw(frame));
        }
    }
}
