//! A goal's cost budget: parsing, display next to the cost, the edit field and what `goal/set` sends.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::{App, Severity};
use vibe_rs::goal::edit::Focus;
use vibe_rs::goal::{self, format, EditForm, Panel};
use vibe_rs::server::{NoticeDetail, PublicGoal, RpcError};

use crate::support::wired::Wired;
use crate::support::{key, render, rows};

fn goal(cost: Value, budget: Value) -> PublicGoal {
    serde_json::from_value(json!({
        "goalId": "goal-1", "revision": 3, "objective": "Ship it", "status": "active",
        "tokenBudget": 50000, "tokensUsed": 12500, "timeUsedSeconds": 240,
        "cost": cost, "costBudgetUsd": budget,
    }))
    .unwrap()
}

fn priced() -> Value {
    json!({"amountUsd": 0.42})
}

#[test]
fn a_cost_budget_parses_from_dollars() {
    for (text, budget) in [
        ("5", 5.0),
        ("5.00", 5.0),
        ("$5", 5.0),
        ("$0.50", 0.5),
        (" 1.5 ", 1.5),
    ] {
        assert_eq!(format::parse_cost_budget(text), Ok(Some(budget)), "{text}");
    }
    assert_eq!(format::parse_cost_budget("  "), Ok(None));
    for text in [
        "0", "$0.00", "-1", "5.", ".5", "5.123", "abc", "$", "$$5", "1e3", "inf", "5$",
    ] {
        assert!(format::parse_cost_budget(text).is_err(), "{text}");
    }
    assert_eq!(format::cost_budget_text(Some(5.0)), "$5.00");
    assert_eq!(format::cost_budget_text(None), "");
}

#[test]
fn the_cost_reads_against_its_budget() {
    let row = |cost, budget| format::row_detail(&goal(cost, budget));
    assert_eq!(row(priced(), json!(1)), "12.5K / 50K · $0.42 / $1.00 · 4m");
    assert_eq!(
        row(Value::Null, json!(5)),
        "12.5K / 50K · $0.00 / $5.00 · 4m"
    );
    assert_eq!(row(priced(), Value::Null), "12.5K / 50K · $0.42 · 4m");
    assert_eq!(row(Value::Null, Value::Null), "12.5K / 50K · 4m");
}

fn notice(event: &str, message: &str, budget: Value) -> String {
    let reached = if event == "budget_limited" && !budget.is_null() {
        json!("cost")
    } else {
        Value::Null
    };
    notice_at(event, message, 12_500, budget, reached)
}

fn notice_at(event: &str, message: &str, tokens: u64, budget: Value, reached: Value) -> String {
    let detail: NoticeDetail = serde_json::from_value(json!({
        "kind": "goal", "event": event, "continuation": 2, "tokensUsed": tokens,
        "tokenBudget": 50_000, "timeUsedSeconds": 60, "cost": priced(), "costBudgetUsd": budget,
        "reachedBudget": reached,
    }))
    .unwrap();
    format::notice_parts(&detail, message).2.join(" · ")
}

#[test]
fn notices_show_the_cost_budget() {
    assert_eq!(
        notice("continued", "", json!(1)),
        "Working on the goal · continuation 2 · 12.5K / 50K tokens"
    );
    assert_eq!(
        notice("completed", "", json!(1)),
        "Goal complete · 12.5K tokens · $0.42 · 1m",
        "a complete goal shows what it spent, not its budgets"
    );
    assert_eq!(
        notice(
            "budget_limited",
            "Goal stopped: cost budget reached",
            json!(0.4)
        ),
        "Goal stopped: cost budget reached · 12.5K / 50K tokens · $0.42 / $0.40 · 1m"
    );
    assert_eq!(
        notice(
            "budget_limited",
            "Goal stopped: budget reached",
            Value::Null
        ),
        "Goal stopped: budget reached · 12.5K / 50K tokens · $0.42 · 1m"
    );
}

#[test]
fn a_budget_stop_names_the_budget_the_server_recorded() {
    assert_eq!(
        notice_at(
            "budget_limited",
            "Goal budget reached",
            50_000,
            json!(0.4),
            json!("token")
        ),
        "Goal stopped: token budget reached · 50K / 50K tokens · $0.42 / $0.40 · 1m"
    );
    assert_eq!(
        notice_at(
            "budget_limited",
            "Goal budget reached",
            50_000,
            json!(0.4),
            json!("cost")
        ),
        "Goal stopped: cost budget reached · 50K / 50K tokens · $0.42 / $0.40 · 1m",
        "the recorded budget stands even when the counts reached both"
    );
    assert_eq!(
        notice_at(
            "budget_limited",
            "Goal budget reached",
            50_000,
            json!(0.4),
            json!("time")
        ),
        "Goal stopped: budget reached · 50K / 50K tokens · $0.42 / $0.40 · 1m",
        "a budget a newer server names reads as a budget"
    );
    let mut stopped = goal(priced(), json!(0.4));
    stopped.status = vibe_rs::server::GoalStatus::BudgetLimited;
    stopped.reached_budget = Some(vibe_rs::server::ReachedBudget::Cost);
    stopped.tokens_used = 50_000;
    assert_eq!(format::status_label(&stopped), "cost budget reached");
    assert_eq!(format::row_detail(&stopped), "cost budget reached");
    stopped.reached_budget = None;
    assert_eq!(format::status_label(&stopped), "budget reached");
}

#[test]
fn a_complete_goal_shows_what_it_spent_without_budgets() {
    let mut done = goal(priced(), json!(1));
    done.status = vibe_rs::server::GoalStatus::Complete;
    assert_eq!(format::row_detail(&done), "complete · 12.5K · $0.42 · 4m");
    assert_eq!(format::spent_summary(&done), "12.5K tokens · $0.42 · 4m");
    let running = goal(priced(), json!(1));
    assert_eq!(
        format::spent_summary(&running),
        "12.5K / 50K tokens · $0.42 / $1.00 · 4m"
    );
}

#[test]
fn a_missing_or_malformed_cost_budget_reads_as_none() {
    for budget in [Value::Null, json!("5"), json!(0), json!(-1), json!({})] {
        assert_eq!(
            goal(Value::Null, budget.clone()).cost_budget_usd,
            None,
            "{budget}"
        );
    }
    assert_eq!(goal(Value::Null, json!(2.5)).cost_budget_usd, Some(2.5));
    let detail: NoticeDetail = serde_json::from_value(json!({"kind": "goal"})).unwrap();
    assert_eq!(detail.cost_budget_usd, None);
}

fn sent(budget: Value, typed: Option<&str>) -> Result<Value, &'static str> {
    let mut form = EditForm::new(&goal(Value::Null, budget), true);
    if let Some(typed) = typed {
        form.cost_budget.text = typed.to_owned();
    }
    form.params()
        .map(|params| serde_json::to_value(params).unwrap())
}

#[test]
fn goal_set_carries_the_cost_budget_only_when_it_changed() {
    assert_eq!(sent(json!(5), None).unwrap().get("costBudgetUsd"), None);
    assert_eq!(
        sent(json!(5), Some("5")).unwrap().get("costBudgetUsd"),
        None
    );
    assert_eq!(sent(Value::Null, None).unwrap().get("costBudgetUsd"), None);
    assert_eq!(sent(json!(5), Some("$7.50")).unwrap()["costBudgetUsd"], 7.5);
    assert_eq!(sent(Value::Null, Some("2")).unwrap()["costBudgetUsd"], 2.0);
    assert_eq!(
        sent(json!(5), Some("")).unwrap()["costBudgetUsd"],
        Value::Null
    );
    assert!(sent(json!(5), Some("five")).is_err());
}

#[test]
fn tab_and_shift_tab_cycle_through_the_three_fields() {
    let mut form = EditForm::new(&goal(Value::Null, json!(5)), true);
    let mut seen = Vec::new();
    for back in [false, false, false, true, true, true] {
        form.switch_field(back);
        seen.push(form.focus);
    }
    use Focus::{Cost, Objective, Tokens};
    assert_eq!(seen, [Tokens, Cost, Objective, Cost, Tokens, Objective]);
}

/// The session's model from a runtime whose models say whether they have prices.
fn on_model(app: &mut App, alias: &str) {
    let runtime = json!({"runtime": {"config": {
        "activeModel": {"alias": alias},
        "models": [
            {"alias": "priced", "costBudgetAvailable": true},
            {"alias": "unpriced", "costBudgetAvailable": false},
            {"alias": "older"},
        ],
    }}});
    vibe_rs::model_picker::apply_runtime(app, &runtime);
}

fn edit_form(app: &App) -> &EditForm {
    match &app.goal.panel {
        Some(Panel::Edit { form, .. }) => form,
        _ => panic!("the edit form is open"),
    }
}

#[test]
fn the_cost_budget_field_follows_the_session_model_prices() {
    for (model, budget, disabled) in [
        ("priced", Value::Null, false),
        ("unpriced", Value::Null, true),
        ("older", Value::Null, true),
        ("missing", Value::Null, true),
        ("unpriced", json!(5), false),
    ] {
        let mut app = App::default();
        on_model(&mut app, model);
        app.goal.goal = Some(goal(Value::Null, budget.clone()));
        goal::command(&mut app, &crate::support::stub(), "edit");
        assert_eq!(
            edit_form(&app).cost_budget_disabled,
            disabled,
            "{model} with budget {budget}"
        );
    }
}

#[test]
fn tab_skips_a_disabled_cost_budget_field() {
    let mut form = EditForm::new(&goal(Value::Null, Value::Null), false);
    let mut seen = Vec::new();
    for back in [false, false, true, true] {
        form.switch_field(back);
        seen.push(form.focus);
    }
    use Focus::{Objective, Tokens};
    assert_eq!(seen, [Tokens, Objective, Tokens, Objective]);
    assert_eq!(form.params().unwrap().cost_budget_usd, None);
}

#[test]
fn an_unpriced_model_still_clears_an_existing_cost_budget() {
    let mut form = EditForm::new(&goal(Value::Null, json!(5)), false);
    assert!(!form.cost_budget_disabled);
    form.switch_field(true);
    assert_eq!(form.focus, Focus::Cost);
    form.cost_budget.text.clear();
    let params = serde_json::to_value(form.params().unwrap()).unwrap();
    assert_eq!(params["costBudgetUsd"], Value::Null);
}

#[tokio::test]
async fn the_edit_form_sends_a_typed_cost_budget() {
    let mut wired = Wired::ready();
    wired.app.set_session_id("s".into());
    on_model(&mut wired.app, "priced");
    wired.app.goal.goal = Some(goal(priced(), Value::Null));
    goal::command(&mut wired.app, &wired.client, "edit");
    for _ in 0..2 {
        goal::handle_key(&mut wired.app, &wired.client, key(KeyCode::Tab));
    }
    goal::paste(&mut wired.app, "$0.50\nignored");
    goal::handle_key(&mut wired.app, &wired.client, key(KeyCode::Enter));
    let request = wired.next_frame().await;
    assert_eq!(request["method"], "goal/set");
    assert_eq!(request["params"]["costBudgetUsd"], 0.5);
}

#[test]
fn a_server_refusal_shows_its_message() {
    let message =
        "The current model has no configured prices, so a cost budget cannot be enforced.";
    let error: RpcError =
        serde_json::from_value(json!({"code": "invalid_params", "message": message})).unwrap();
    let (severity, text) = goal::request::failure_notice(&error);
    assert_eq!((severity, text.as_str()), (Severity::Error, message));
}

fn screen(app: &mut App) -> String {
    rows(&render(80, 34, |frame| app.draw(frame))).join("\n")
}

#[test]
fn the_panel_and_the_edit_form_show_the_cost_budget() {
    let mut app = App::default();
    app.goal.goal = Some(goal(priced(), json!(1)));
    app.goal.panel = Some(Panel::Detail);
    let detail = screen(&mut app);
    assert!(detail.contains("Cost    $0.42 / $1.00  "), "{detail}");
    app.goal.goal = Some(goal(Value::Null, json!(5)));
    let detail = screen(&mut app);
    assert!(detail.contains("Cost    $0.00 / $5.00"), "{detail}");
    assert!(
        !detail.contains("Estimated"),
        "no basis without a cost: {detail}"
    );
    let form = Box::new(EditForm::new(app.goal.goal.as_ref().unwrap(), true));
    app.goal.panel = Some(Panel::Edit {
        form,
        nested: false,
    });
    let edit = screen(&mut app);
    assert!(
        edit.contains("Cost budget") && edit.contains("$5.00"),
        "{edit}"
    );
}

#[test]
fn a_disabled_cost_budget_field_says_why() {
    let mut app = App::default();
    let unpriced = goal(Value::Null, Value::Null);
    let form = Box::new(EditForm::new(&unpriced, false));
    app.goal.goal = Some(unpriced);
    app.goal.panel = Some(Panel::Edit {
        form,
        nested: false,
    });
    let edit = screen(&mut app);
    assert!(
        edit.contains("Cost budget")
            && edit.contains("Cost budgets need a model with configured prices.")
            && !edit.contains("No limit (e.g. $5"),
        "{edit}"
    );
}
