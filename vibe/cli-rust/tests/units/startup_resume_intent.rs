//! `--continue`/`--resume` CLI intent resolution.

use clap::Parser;
use serde_json::json;
use vibe_rs::cli::{Cli, StartupResume};
use vibe_rs::server::{AgentConfig, RequestFailure, RpcError, WorktreeInput, HISTORY_LIMIT};
use vibe_rs::startup::{continue_params, nothing_to_continue, resume_params, start_kind};

#[test]
fn continue_and_resume_flags_resolve_the_startup_intent() {
    for (case, args, want) in [
        ("no flags", &[][..], StartupResume::None),
        ("--continue", &["--continue"], StartupResume::Continue),
        ("-c", &["-c"], StartupResume::Continue),
        (
            "resume with id",
            &["--resume", "abc123"],
            StartupResume::ById("abc123".into()),
        ),
        ("resume without id", &["--resume"], StartupResume::Picker),
    ] {
        let cli = Cli::parse_from([&["vibe-rs"][..], args].concat());
        assert_eq!(cli.startup_resume(), want, "{case}");
    }
}

/// Only a session a resume replaces at once starts as a warm-up; the picker's is the user's own.
#[test]
fn only_a_resume_or_continue_starts_a_warm_up_session() {
    assert_eq!(
        start_kind(&StartupResume::ById("abc".into())),
        Some("ephemeral")
    );
    assert_eq!(start_kind(&StartupResume::Continue), Some("ephemeral"));
    assert_eq!(start_kind(&StartupResume::Picker), None);
    assert_eq!(start_kind(&StartupResume::None), None);
}

fn terminal_config() -> AgentConfig {
    AgentConfig {
        cwd: Some("/work".into()),
        terminal_key: Some("/dev/ttys003".into()),
        worktree: Some(WorktreeInput::Auto { prompt: None }),
        ..Default::default()
    }
}

/// The server picks the session, so continue names none and sends the terminal.
#[test]
fn continue_sends_the_terminal_without_a_session_or_worktree() {
    assert_eq!(
        continue_params(&terminal_config()),
        json!({
            "agentConfig": {"cwd": "/work", "terminalKey": "/dev/ttys003"},
            "historyLimit": HISTORY_LIMIT,
        })
    );
}

#[test]
fn resume_sends_the_terminal_without_a_worktree() {
    let params = resume_params("abc", &terminal_config());
    assert_eq!(params["sessionId"], "abc");
    assert_eq!(
        params["agentConfig"],
        json!({"cwd": "/work", "terminalKey": "/dev/ttys003"})
    );
}

fn not_found(data: Option<serde_json::Value>) -> anyhow::Error {
    anyhow::Error::new(RequestFailure::Rpc(RpcError {
        code: json!("not_found"),
        message: "nope".into(),
        data,
    }))
}

/// Only the server's "nothing to continue" starts fresh; other misses, like disabled logging, say why.
#[test]
fn only_nothing_to_continue_counts_as_no_previous_session() {
    let nothing = not_found(Some(json!({"harnessCode": "nothing_to_continue"})));
    assert!(nothing_to_continue(&nothing));
    assert!(!nothing_to_continue(&not_found(None)));
}
