//! `/goal` panels in short terminals, stale-goal guards, and the resume prompt's digits.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::App;
use vibe_rs::feedback::Message;
use vibe_rs::goal::edit::Focus;
use vibe_rs::goal::{self, EditForm, Panel};
use vibe_rs::server::PublicGoal;
use vibe_rs::vim::{Mode, Vim};

use crate::support::wired::Wired;
use crate::support::{key, press, render, send_key, stub};

fn goal_with(goal_id: &str, objective: &str) -> PublicGoal {
    serde_json::from_value(json!({
        "goalId": goal_id, "revision": 1, "objectiveRevision": 1,
        "objective": objective, "status": "active", "tokenBudget": 50000,
        "tokensUsed": 12500, "timeUsedSeconds": 240,
    }))
    .unwrap()
}

fn long_goal() -> PublicGoal {
    goal_with(
        "goal-1",
        &"Make the parity suite pass on every platform. ".repeat(12),
    )
}

fn panels() -> Vec<Panel> {
    let confirm = |app: &mut App| {
        goal::command(app, &stub(), "clear");
        app.goal.panel.take().expect("the clear confirmation")
    };
    let mut app = App::default();
    app.goal.goal = Some(long_goal());
    vec![
        Panel::Detail,
        Panel::Edit {
            form: Box::new(EditForm::new(&long_goal(), true)),
            nested: false,
        },
        Panel::Edit {
            form: Box::new(EditForm::new(&long_goal(), false)),
            nested: false,
        },
        confirm(&mut app),
    ]
}

#[test]
fn goal_panels_render_in_short_and_narrow_terminals() {
    for width in [12, 40, 80] {
        for height in 1..=30 {
            for panel in panels() {
                let mut app = App::default();
                app.goal.goal = Some(long_goal());
                app.goal.panel = Some(panel);
                render(width, height, |frame| app.draw(frame));
            }
        }
    }
}

fn in_session(app: &mut App) {
    app.set_session_id("s".to_owned());
    app.goal.goal = Some(goal_with("goal-a", "A"));
}

#[tokio::test]
async fn an_edit_saves_only_onto_the_goal_it_opened_on() {
    let mut wired = Wired::ready();
    in_session(&mut wired.app);
    goal::command(&mut wired.app, &wired.client, "edit");
    wired.app.goal.goal = Some(goal_with("goal-b", "B"));
    goal::handle_key(&mut wired.app, &wired.client, key(KeyCode::Enter));
    let request = wired.next_frame().await;
    assert_eq!(request["method"], "goal/set");
    assert_eq!(request["params"]["expectedGoalId"], "goal-a");
    assert_eq!(request["params"]["expectedRevision"], 1);
}

#[tokio::test]
async fn a_clear_confirmation_clears_only_the_goal_it_opened_on() {
    let mut wired = Wired::ready();
    in_session(&mut wired.app);
    goal::command(&mut wired.app, &wired.client, "clear");
    wired.app.goal.goal = Some(goal_with("goal-b", "B"));
    goal::handle_key(&mut wired.app, &wired.client, key(KeyCode::Enter));
    let request = wired.next_frame().await;
    assert_eq!(request["method"], "goal/clear");
    assert_eq!(request["params"]["expectedGoalId"], "goal-a");
}

fn suspended_app() -> App {
    let mut app = App::default();
    let mut suspended = goal_with("goal-1", "Ship it");
    suspended.status = vibe_rs::server::GoalStatus::Paused;
    suspended.status_reason = Some("suspended".into());
    goal::adopt(&mut app, Some(Box::new(suspended)), true);
    assert!(app.goal.resume_prompt);
    app
}

#[test]
fn digits_answer_the_resume_prompt_in_vim_normal_mode() {
    let mut app = suspended_app();
    app.vim = Vim {
        enabled: true,
        mode: Mode::Normal,
        ..Vim::default()
    };
    send_key(&mut app, key(KeyCode::Char('2')));
    assert!(!app.goal.resume_prompt);
}

#[test]
fn a_digit_rates_the_turn_before_it_answers_the_resume_prompt() {
    let mut app = suspended_app();
    app.feedback.message = Message::Prompt;
    press(&mut app, KeyCode::Char('1'));
    assert!(app.feedback.message == Message::ThankYou);
    assert!(app.goal.resume_prompt, "the goal stays paused");
}

#[tokio::test]
async fn shift_tab_in_the_edit_form_switches_the_field_not_the_policy() {
    let client = stub();
    let mut app = App::default();
    in_session(&mut app);
    let policies: Vec<Value> = ["ask", "accept-edits"]
        .iter()
        .map(|name| json!({"name": name, "displayName": name}))
        .collect();
    let runtime = json!({"runtime": {
        "activeApprovalPolicy": {"name": "ask"},
        "approvalPolicies": policies,
        "config": {
            "activeModel": {"alias": "m"},
            "models": [{"alias": "m", "costBudgetAvailable": true}],
        },
    }});
    vibe_rs::agents::apply_runtime(&mut app, &runtime);
    vibe_rs::model_picker::apply_runtime(&mut app, &runtime);
    goal::command(&mut app, &client, "edit");
    let shift_tab = key(KeyCode::BackTab);
    if vibe_rs::input::handle_priority_key(&mut app, &client, shift_tab).is_none() {
        goal::handle_key(&mut app, &client, shift_tab);
    }
    assert_eq!(app.agents.desired, None);
    let Some(Panel::Edit { form, .. }) = &app.goal.panel else {
        panic!("the edit form stays open");
    };
    assert_eq!(
        form.focus,
        Focus::Cost,
        "Shift+Tab wraps back to the last field"
    );
}
