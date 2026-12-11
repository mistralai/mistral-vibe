//! Interactive-mode session flags built from the shared CLI flags.

use clap::Parser;
use vibe_rs::cli::Cli;

fn config_from(args: &[&str]) -> vibe_rs::server::AgentConfig {
    let cli = Cli::parse_from(args);
    cli.interactive_agent_config(Some("/work".into()), None, None)
        .unwrap()
}

#[test]
fn interactive_defaults() {
    let config = config_from(&["vibe-rs"]);
    assert_eq!(config.cwd.as_deref(), Some("/work"));
    assert_eq!(config.agent, None);
    assert_eq!(config.approval_policy, None);
    assert!(!config.auto_approve);
    assert!(config.enabled_tools.is_empty());
    assert!(config.disabled_tools.is_empty());
    // Budget flags stay headless-only.
    assert_eq!(config.max_turns, None);
    assert_eq!(config.max_price, None);
    assert_eq!(config.max_session_tokens, None);
    assert!(!config.headless);
    assert!(!config.trust_workspace);
    assert!(config.workspace_roots.is_empty());
}

#[test]
fn interactive_yolo_without_agent_is_a_session_wide_bypass() {
    let config = config_from(&["vibe-rs", "--yolo"]);
    assert_eq!(config.agent, None);
    assert!(config.auto_approve);
}

#[test]
fn interactive_smart_approve_selects_the_policy() {
    let config = config_from(&["vibe-rs", "--smart-approve"]);
    assert_eq!(config.agent, None);
    assert_eq!(config.approval_policy.as_deref(), Some("smart-approve"));
    assert!(!config.auto_approve);
}

#[test]
fn interactive_approval_policy_flag_is_sent_with_the_agent() {
    let config = config_from(&["vibe-rs", "--agent", "reviewer", "--approval-policy", "ask"]);
    assert_eq!(config.agent.as_deref(), Some("reviewer"));
    assert_eq!(config.approval_policy.as_deref(), Some("ask"));
}

#[test]
fn interactive_tool_filters_and_trust_are_wired() {
    // Repeat the flag for several values; commas stay literal.
    let config = config_from(&[
        "vibe-rs",
        "--enabled-tools",
        "bash",
        "--enabled-tools",
        "edit",
        "--disabled-tools",
        "web_search",
        "--trust",
    ]);
    assert_eq!(config.enabled_tools, ["bash", "edit"]);
    assert_eq!(config.disabled_tools, ["web_search"]);
    assert!(config.trust_workspace);
}

#[test]
fn interactive_add_dir_rejects_missing_paths() {
    let error = Cli::parse_from(["vibe-rs", "--add-dir", "/does/not/exist"])
        .interactive_agent_config(None, None, None)
        .unwrap_err();
    assert!(error.to_string().contains("--add-dir"));
}

#[test]
fn model_and_thinking_apply_to_the_new_session() {
    let cli = Cli::parse_from(["vibe-rs", "--model", "devstral-small", "--thinking", "high"]);

    let start = cli.start_model().unwrap();

    assert_eq!(start.model.as_deref(), Some("devstral-small"));
    assert_eq!(start.thinking.as_deref(), Some("high"));
}

#[test]
fn model_with_a_resume_is_a_usage_error() {
    for resume in [&["-c"][..], &["--resume"][..], &["--resume", "abc"][..]] {
        let mut args = vec!["vibe-rs", "--model", "devstral-small"];
        args.extend_from_slice(resume);

        let err = Cli::parse_from(args).start_model().unwrap_err();

        assert_eq!(err, "--model only applies to a new session");
    }
}

#[test]
fn session_id_names_the_new_session_in_its_canonical_form() {
    let cli = Cli::parse_from([
        "vibe-rs",
        "--session-id",
        "0B6C3F9E-2D4A-4E8B-9C1F-5A7D3E2B1C0A",
    ]);

    let start = cli.start_model().unwrap();

    assert_eq!(
        start.session_id.as_deref(),
        Some("0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a")
    );
}

#[test]
fn session_id_must_be_a_hyphenated_uuid() {
    for value in [
        "my-session",
        "0b6c3f9e2d4a4e8b9c1f5a7d3e2b1c0a",
        "{0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a}",
    ] {
        let err = Cli::try_parse_from(["vibe-rs", "--session-id", value]).unwrap_err();

        assert_eq!(err.kind(), clap::error::ErrorKind::ValueValidation);
        assert!(err
            .to_string()
            .contains(&format!("'{value}' is not a hyphenated UUID")));
    }
}

#[test]
fn session_id_with_a_resume_is_a_usage_error() {
    let id = "0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a";
    for resume in [&["-c"][..], &["--resume"][..], &["--resume", "abc"][..]] {
        let mut args = vec!["vibe-rs", "--session-id", id];
        args.extend_from_slice(resume);

        let err = Cli::try_parse_from(args).unwrap_err();

        assert_eq!(err.kind(), clap::error::ErrorKind::ArgumentConflict);
    }
}

#[test]
fn session_id_names_the_headless_run_s_new_session() {
    let id = "0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a";
    let cli = Cli::parse_from(["vibe-rs", "-p", "hi", "--session-id", id]);

    let options = cli.headless_options(None).unwrap();
    let params =
        vibe_rs::headless::start_params(&options, vibe_rs::server::AgentConfig::default(), 200);
    let value = serde_json::to_value(&params).unwrap();

    assert_eq!(value["sessionId"], id);
    assert_eq!(value.get("sessionOnly"), None);
}
