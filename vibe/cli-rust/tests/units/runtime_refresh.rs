//! Runtime refreshes preserve live completion and agent choices, and apply live display settings.

use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::{event, CommandEvent};
use vibe_rs::server::{AgentSummary, ApprovalPolicySummary};
use vibe_rs::utils::startup_cache::StartupConfig;
use vibe_rs::{agents, event_handler};

fn agent(name: &str) -> AgentSummary {
    AgentSummary {
        name: name.to_owned(),
        display_name: name.to_owned(),
        ..Default::default()
    }
}

fn policy(name: &str) -> ApprovalPolicySummary {
    ApprovalPolicySummary {
        name: name.to_owned(),
        display_name: name.to_owned(),
        ..Default::default()
    }
}

#[test]
fn reload_keeps_the_runtime_wrapper_when_refreshing_skills() {
    let response = json!({
        "runtime": {
            "skills": [{
                "name": "project-skill",
                "description": "Project skill",
                "userInvocable": true,
            }],
        },
    });
    let CommandEvent::Runtime(runtime, _) = event::reload_result(response) else {
        panic!("a reload response with runtime state must refresh the runtime");
    };
    let mut app = App::default();
    app.chat_input.load_full_text("/".into());

    event_handler::apply_runtime_value(&mut app, &runtime);

    assert!(app
        .completion
        .entries
        .iter()
        .any(|entry| entry.label == "/project-skill" && entry.description == "Project skill"));
}

#[test]
fn runtime_refresh_does_not_reset_the_painted_agent_or_policy_to_the_default() {
    let mut app = App::default();
    app.set_status(Status::Ready);
    app.agents.active = agent("reviewer");
    app.agents.active_policy = policy("ask");
    let config = StartupConfig {
        default_agent: "default".into(),
        agents: vec![agent("default"), agent("reviewer")],
        default_approval_policy: "auto-approve".into(),
        approval_policies: vec![policy("ask"), policy("auto-approve")],
        ..Default::default()
    };

    agents::show_startup_agents(&mut app, &config);

    assert_eq!(app.agents.active.name, "reviewer");
    assert_eq!(app.agents.active_policy.name, "ask");
}

#[test]
fn a_runtime_update_hides_reasoning_when_show_thinking_nodes_turns_off() {
    let mut app = App::default();
    app.view
        .transcript
        .add(&json!({"entry": {"id": "r1", "type": "reasoning", "text": "thinking"}}));
    app.view.transcript.set_show_reasoning(true);
    assert!(!app.view.transcript.is_empty());
    let reasoning = json!({"id": "r2", "type": "reasoning", "text": "thinking"});
    app.subagents
        .transcripts
        .replace_history("child", vec![reasoning], true, true);
    let child_is_empty = |app: &App| {
        app.subagents
            .transcripts
            .child("child")
            .unwrap()
            .transcript
            .is_empty()
    };
    assert!(!child_is_empty(&app));

    event_handler::apply_runtime_value(
        &mut app,
        &json!({"runtime": {"config": {"showThinkingNodes": false}}}),
    );

    assert!(app.view.transcript.is_empty());
    assert!(child_is_empty(&app));
}
