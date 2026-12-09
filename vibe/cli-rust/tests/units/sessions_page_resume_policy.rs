//! A session opened from the sessions page resumes with the launch's approval
//! flags only when the page is the startup picker.

use crossterm::event::{KeyCode, KeyEvent};
use serde_json::Value;
use vibe_rs::server::ApprovalPolicySummary;
use vibe_rs::sessions_page::row::Session;
use vibe_rs::sessions_page::{self, keys, Trigger};

use crate::support::wired::Wired;

/// A session launched with `--approval-policy auto-approve --yolo --agent <agent>`
/// whose sessions page, opened by `trigger`, lists one saved session.
fn page_opened_by(trigger: Trigger, agent: &str) -> Wired {
    let mut harness = Wired::ready();
    let app = &mut harness.app;
    app.session.cwd = Some("/work".into());
    app.session.agent_config.approval_policy = Some("auto-approve".into());
    app.session.agent_config.auto_approve = true;
    app.session.agent_config.agent = Some(agent.into());
    sessions_page::open(app, &harness.client, trigger);
    let generation = app.sessions_page.generation;
    let page = sessions_page::Event::Page {
        generation,
        sessions: vec![Session {
            id: "saved".into(),
            title: "saved".into(),
            cwd: Some("/work".into()),
            ..Default::default()
        }],
        next: None,
    };
    sessions_page::apply_event(app, &harness.client, page);
    harness
}

/// Press Enter on the listed session and return the `agentConfig` it resumes with.
async fn opened_config(harness: &mut Wired) -> Value {
    keys::handle_key(
        &mut harness.app,
        &harness.client,
        KeyEvent::from(KeyCode::Enter),
    );
    let resume = harness
        .sent_frames()
        .await
        .into_iter()
        .find(|frame| frame["method"] == "session/resume")
        .expect("the open resumes the session");
    assert_eq!(resume["params"]["sessionId"], "saved");
    resume["params"]["agentConfig"].clone()
}

#[tokio::test]
async fn a_page_open_after_startup_leaves_the_launch_approval_flags_and_any_policy_named_agent_behind(
) {
    for trigger in [
        Trigger::Left,
        Trigger::ResumeCommand,
        Trigger::SessionsCommand,
    ] {
        for agent in ["ask", "accept-edits", "smart-approve", "auto-approve"] {
            let mut harness = page_opened_by(trigger, agent);

            let config = opened_config(&mut harness).await;

            let config = config.as_object().unwrap();
            for key in ["approvalPolicy", "autoApprove", "agent"] {
                assert!(!config.contains_key(key), "{trigger:?} {agent} sent {key}");
            }
        }
    }
}

#[tokio::test]
async fn a_page_open_after_startup_keeps_a_launch_agent_that_names_no_policy() {
    let mut harness = page_opened_by(Trigger::Left, "reviewer");

    let config = opened_config(&mut harness).await;

    assert_eq!(config["agent"], "reviewer");
    assert!(config.get("approvalPolicy").is_none());
}

#[tokio::test]
async fn the_startup_picker_resumes_with_the_launch_approval_flags() {
    let mut harness = page_opened_by(Trigger::Startup, "ask");

    let config = opened_config(&mut harness).await;

    assert_eq!(config["approvalPolicy"], "auto-approve");
    assert_eq!(config["autoApprove"], true);
    assert_eq!(config["agent"], "ask");
}

#[tokio::test]
async fn a_new_session_from_the_page_keeps_the_launch_flags() {
    let mut harness = page_opened_by(Trigger::Left, "ask");

    keys::handle_key(
        &mut harness.app,
        &harness.client,
        KeyEvent::from(KeyCode::Char('n')),
    );
    let start = harness
        .sent_frames()
        .await
        .into_iter()
        .find(|frame| frame["method"] == "session/start")
        .expect("the key starts a session");

    assert_eq!(
        start["params"]["agentConfig"]["approvalPolicy"],
        "auto-approve"
    );
    assert_eq!(start["params"]["agentConfig"]["autoApprove"], true);
}

#[tokio::test]
async fn a_page_open_after_startup_drops_a_launch_agent_naming_a_policy_the_server_lists() {
    let mut harness = page_opened_by(Trigger::Left, "team-policy");
    harness.app.agents.policies = vec![ApprovalPolicySummary {
        name: "team-policy".into(),
        ..Default::default()
    }];

    let config = opened_config(&mut harness).await;

    assert!(config.get("agent").is_none());
}
