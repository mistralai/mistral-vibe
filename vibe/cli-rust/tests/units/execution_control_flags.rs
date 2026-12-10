//! `--agent` / `--approval-policy` / `--auto-approve` (`--yolo`) / `--smart-approve` parsing, resolution, and wire serialization.

use clap::{CommandFactory, Parser};
use serde_json::{json, Value};
use vibe_rs::cli::{Cli, ExecutionControl};
use vibe_rs::server::{AgentConfig, SessionStartParams, HISTORY_LIMIT};

fn control(args: &[&str]) -> ExecutionControl {
    Cli::try_parse_from(std::iter::once("vibe").chain(args.iter().copied()))
        .expect("flags parse")
        .execution_control()
}

#[test]
fn no_flags_resolve_to_defaults() {
    assert_eq!(control(&[]), ExecutionControl::default());
    assert_eq!(control(&[]).agent, None);
    assert!(!control(&[]).auto_approve);
}

#[test]
fn agent_and_approval_policy_flags_select_them() {
    for (case, args, approval_policy) in [
        ("agent", &["--agent", "reviewer"][..], None),
        (
            "policy alongside the agent",
            &["--agent", "reviewer", "--approval-policy", "ask"],
            Some("ask"),
        ),
    ] {
        let want = ExecutionControl {
            agent: Some("reviewer".into()),
            approval_policy: approval_policy.map(Into::into),
            auto_approve: false,
        };
        assert_eq!(control(args), want, "{case}");
    }
}

#[test]
fn smart_approve_conflicts_with_approval_policy() {
    let parsed = Cli::try_parse_from(["vibe", "--smart-approve", "--approval-policy", "ask"]);
    assert!(parsed.is_err());
}

#[test]
fn auto_approve_and_yolo_resolve_identically() {
    let auto = control(&["--auto-approve"]);
    let yolo = control(&["--yolo"]);
    assert_eq!(
        auto,
        ExecutionControl {
            agent: None,
            approval_policy: None,
            auto_approve: true,
        }
    );
    assert_eq!(auto, yolo);
}

#[test]
fn smart_approve_selects_the_policy_and_keeps_the_agent() {
    let control = control(&["--smart-approve", "--agent", "reviewer"]);
    assert_eq!(control.agent, Some("reviewer".into()));
    assert_eq!(control.approval_policy, Some("smart-approve".into()));
}

#[test]
fn exec_control_flags_coexist_with_resume_flags() {
    let cli = Cli::try_parse_from(["vibe", "--agent", "reviewer", "--continue"])
        .expect("flags parse together");
    assert!(cli.continue_session);
    assert_eq!(cli.execution_control().agent, Some("reviewer".into()));
}

#[test]
fn agent_config_serializes_exec_control_camel_case() {
    let value: Value = serde_json::to_value(AgentConfig {
        cwd: Some("/x".into()),
        agent: Some("reviewer".into()),
        approval_policy: Some("smart-approve".into()),
        auto_approve: true,
        ..Default::default()
    })
    .unwrap();
    assert_eq!(
        value,
        json!({"cwd": "/x", "agent": "reviewer", "approvalPolicy": "smart-approve", "autoApprove": true})
    );
}

#[test]
fn agent_config_omits_auto_approve_when_false() {
    let value: Value = serde_json::to_value(AgentConfig {
        cwd: None,
        agent: Some("ask".into()),
        auto_approve: false,
        ..Default::default()
    })
    .unwrap();
    assert_eq!(value, json!({"agent": "ask"}));
}

#[test]
fn session_start_params_without_flags_match_default_payload() {
    let params = SessionStartParams {
        agent_config: AgentConfig {
            cwd: Some("/work".into()),
            agent: None,
            auto_approve: false,
            ..Default::default()
        },
        history_limit: HISTORY_LIMIT,
        model: None,
        reasoning_effort: None,
        session_only: false,
        kind: None,
        session_id: None,
    };
    let value: Value = serde_json::to_value(&params).unwrap();
    assert_eq!(value["agentConfig"], json!({"cwd": "/work"}));
}

#[test]
fn smart_approve_resolves_the_policy_in_headless_options() {
    let cli = Cli::parse_from(["vibe", "-p", "hi", "--smart-approve"]);
    let options = cli.headless_options(None).unwrap();
    assert_eq!(options.agent, None);
    assert_eq!(options.approval_policy.as_deref(), Some("smart-approve"));
    assert!(!options.auto_approve);
}

#[test]
fn headless_yolo_without_agent_is_a_session_wide_bypass() {
    let cli = Cli::parse_from(["vibe", "-p", "hi", "--yolo"]);
    let options = cli.headless_options(None).unwrap();
    let config = vibe_rs::headless::agent_config(&options, Some("/work".into()), None).unwrap();
    assert!(config.agent.is_none());
    assert!(config.auto_approve);
    let params = SessionStartParams {
        agent_config: config,
        history_limit: HISTORY_LIMIT,
        model: None,
        reasoning_effort: None,
        session_only: false,
        kind: None,
        session_id: None,
    };
    let value: Value = serde_json::to_value(&params).unwrap();
    assert!(value["agentConfig"].get("agent").is_none());
    assert_eq!(value["agentConfig"]["autoApprove"], true);
}

fn flag_help(long: &str) -> String {
    let command = Cli::command();
    let arg = command
        .get_arguments()
        .find(|arg| arg.get_long() == Some(long));
    arg.and_then(|arg| arg.get_help())
        .map(ToString::to_string)
        .unwrap_or_default()
}

fn help_names(help: &str, name: &str) -> bool {
    help.split(|c: char| !(c.is_alphanumeric() || c == '-'))
        .any(|word| word == name)
}

#[test]
fn help_lists_the_approval_policies_under_both_flags() {
    let policies = ["ask", "accept-edits", "smart-approve", "auto-approve"];
    for flag in ["agent", "approval-policy"] {
        let help = flag_help(flag);
        for policy in policies {
            assert!(help_names(&help, policy), "--{flag}: {help}");
        }
    }
    assert!(!flag_help("approval-policy").contains("custom"));
    assert!(flag_help("agent").contains("--approval-policy"));
}

#[test]
fn auto_approve_help_names_the_policy_not_an_agent() {
    let help = flag_help("auto-approve");
    assert!(help_names(&help, "auto-approve"), "{help}");
    assert!(!help.contains("agent"), "{help}");
}
