//! Unit tests for CLI invocation detection, resume argv reconstruction, and quit reasons.

use std::ffi::OsStr;
use std::path::Path;

use vibe_rs::cli::StartModel;
use vibe_rs::event_loop::QuitReason;
use vibe_rs::invocation::{build_resume_argv, Invocation, ResumeSpec};
use vibe_rs::server::signal::SignalKind;
use vibe_rs::server::AgentConfig;

#[test]
fn resolve_prefers_launcher_env_then_argv0_then_current_exe() {
    let cwd = Path::new("/workspace/project");
    let exe = Path::new("/opt/vibe/_bin/vibe-rs");

    assert_eq!(
        Invocation::resolve(
            Some("/usr/local/bin/vibe"),
            Some(OsStr::new("/opt/vibe/_bin/vibe-rs")),
            Some(cwd),
            Some(exe),
        )
        .program,
        "/usr/local/bin/vibe"
    );
    assert_eq!(
        Invocation::resolve(
            Some("vibe"),
            Some(OsStr::new("/opt/vibe/_bin/vibe-rs")),
            Some(cwd),
            Some(exe),
        )
        .program,
        "vibe"
    );
    assert_eq!(
        Invocation::resolve(
            None,
            Some(OsStr::new("./target/release/vibe-rs")),
            Some(cwd),
            Some(exe),
        )
        .program,
        "/workspace/project/target/release/vibe-rs"
    );
    assert_eq!(
        Invocation::resolve(None, Some(OsStr::new("../bin/vibe")), Some(cwd), Some(exe),).program,
        "/workspace/bin/vibe"
    );
    assert_eq!(
        Invocation::resolve(None, Some(OsStr::new("-vibe")), Some(cwd), Some(exe)).program,
        "/opt/vibe/_bin/vibe-rs"
    );
    assert_eq!(Invocation::resolve(None, None, None, None).program, "vibe");
}

#[test]
fn build_resume_argv_omits_start_model_when_resuming_session() {
    let invocation = Invocation::new("/usr/local/bin/vibe");
    let agent_config = AgentConfig {
        agent: Some("explore".to_owned()),
        approval_policy: Some("smart-approve".to_owned()),
        auto_approve: true,
        enabled_tools: vec!["bash".to_owned()],
        disabled_tools: vec!["web_search".to_owned()],
        trust_workspace: true,
        workspace_roots: vec!["/extra/dir".to_owned()],
        ..AgentConfig::default()
    };
    let start_model = StartModel {
        model: Some("mistral-large".to_owned()),
        thinking: Some("high".to_owned()),
        session_id: None,
    };

    let resumed = build_resume_argv(&ResumeSpec {
        invocation: &invocation,
        resumable_session_id: Some("sess-123"),
        agent_config: &agent_config,
        start_model: &start_model,
        active_agent: Some("explore"),
        active_policy: Some("auto-approve"),
        default_agent: Some("default"),
        default_policy: Some("default"),
        session_bypass: false,
    });
    assert_eq!(
        resumed,
        vec![
            "/usr/local/bin/vibe",
            "--resume",
            "sess-123",
            "--agent",
            "explore",
            "--approval-policy",
            "auto-approve",
            "--enabled-tools",
            "bash",
            "--disabled-tools",
            "web_search",
            "--trust",
            "--add-dir",
            "/extra/dir",
        ]
    );
}

#[test]
fn build_resume_argv_keeps_start_model_before_session_is_resumable() {
    let invocation = Invocation::new("vibe");
    let start_model = StartModel {
        model: Some("devstral".to_owned()),
        thinking: Some("medium".to_owned()),
        session_id: None,
    };

    let fresh = build_resume_argv(&ResumeSpec {
        invocation: &invocation,
        resumable_session_id: None,
        agent_config: &AgentConfig::default(),
        start_model: &start_model,
        active_agent: Some("default"),
        active_policy: Some("default"),
        default_agent: Some("default"),
        default_policy: Some("default"),
        session_bypass: false,
    });
    assert_eq!(
        fresh,
        vec!["vibe", "--model", "devstral", "--thinking", "medium"]
    );
}

#[test]
fn build_resume_argv_keeps_the_session_id_until_the_session_is_saved() {
    let invocation = Invocation::new("vibe");
    let id = "0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a";
    let start_model = StartModel {
        session_id: Some(id.to_owned()),
        ..StartModel::default()
    };
    let agent_config = AgentConfig::default();
    let spec = |resumable_session_id| ResumeSpec {
        invocation: &invocation,
        resumable_session_id,
        agent_config: &agent_config,
        start_model: &start_model,
        active_agent: None,
        active_policy: None,
        default_agent: None,
        default_policy: None,
        session_bypass: false,
    };

    let fresh = build_resume_argv(&spec(None));
    let saved = build_resume_argv(&spec(Some(id)));

    assert_eq!(fresh, vec!["vibe", "--session-id", id]);
    assert_eq!(saved, vec!["vibe", "--resume", id]);
}

#[test]
fn quit_reason_distinguishes_user_exit_from_terminal_loss() {
    assert!(QuitReason::User.is_user_initiated());
    assert!(!QuitReason::User.is_terminal_loss());

    assert!(QuitReason::Signal(SignalKind::Interrupt).is_user_initiated());
    assert!(!QuitReason::Signal(SignalKind::Interrupt).is_terminal_loss());
    assert!(!SignalKind::Interrupt.is_external_termination());

    assert!(!QuitReason::Signal(SignalKind::Terminate).is_user_initiated());
    assert!(QuitReason::Signal(SignalKind::Terminate).is_terminal_loss());
    assert!(SignalKind::Terminate.is_external_termination());

    assert!(!QuitReason::Signal(SignalKind::Hangup).is_user_initiated());
    assert!(QuitReason::Signal(SignalKind::Hangup).is_terminal_loss());
    assert!(SignalKind::Hangup.is_external_termination());

    assert!(!QuitReason::TerminalLost.is_user_initiated());
    assert!(QuitReason::TerminalLost.is_terminal_loss());
}

#[test]
fn build_resume_argv_preserves_flag_order_and_spelling_from_raw_args() {
    let invocation = Invocation {
        program: "vibe".to_owned(),
        raw_args: vec![
            "--trust".to_owned(),
            "--approval-policy=ask".to_owned(),
            "--agent".to_owned(),
            "reviewer".to_owned(),
            "initial prompt".to_owned(),
        ],
    };
    let agent_config = AgentConfig {
        agent: Some("reviewer".to_owned()),
        approval_policy: Some("ask".to_owned()),
        trust_workspace: true,
        ..AgentConfig::default()
    };
    let argv = build_resume_argv(&ResumeSpec {
        invocation: &invocation,
        resumable_session_id: Some("11111111-1111-4111-8111-111111111111"),
        agent_config: &agent_config,
        start_model: &StartModel::default(),
        active_agent: Some("reviewer"),
        active_policy: Some("ask"),
        default_agent: Some("default"),
        default_policy: Some("default"),
        session_bypass: false,
    });
    assert_eq!(
        argv,
        vec![
            "vibe",
            "--resume",
            "11111111-1111-4111-8111-111111111111",
            "--trust",
            "--approval-policy=ask",
            "--agent",
            "reviewer",
        ]
    );
}

#[test]
fn build_resume_argv_preserves_smart_approve_and_yolo_aliases() {
    let smart_invocation = Invocation {
        program: "vibe".to_owned(),
        raw_args: vec![
            "--resume".to_owned(),
            "00000000-0000-4000-8000-000000000000".to_owned(),
            "--trust".to_owned(),
            "--smart-approve".to_owned(),
        ],
    };
    let smart_config = AgentConfig {
        approval_policy: Some("smart-approve".to_owned()),
        trust_workspace: true,
        ..AgentConfig::default()
    };
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &smart_invocation,
            resumable_session_id: Some("22222222-2222-4222-8222-222222222222"),
            agent_config: &smart_config,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("smart-approve"),
            default_agent: Some("default"),
            default_policy: Some("default"),
            session_bypass: false,
        }),
        vec![
            "vibe",
            "--resume",
            "22222222-2222-4222-8222-222222222222",
            "--trust",
            "--smart-approve",
        ]
    );

    let yolo_invocation = Invocation {
        program: "vibe".to_owned(),
        raw_args: vec!["--trust".to_owned(), "--yolo".to_owned()],
    };
    let yolo_config = AgentConfig {
        auto_approve: true,
        trust_workspace: true,
        ..AgentConfig::default()
    };
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &yolo_invocation,
            resumable_session_id: Some("22222222-2222-4222-8222-222222222222"),
            agent_config: &yolo_config,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("auto-approve"),
            default_agent: Some("default"),
            default_policy: Some("ask"),
            session_bypass: false,
        }),
        vec![
            "vibe",
            "--resume",
            "22222222-2222-4222-8222-222222222222",
            "--trust",
            "--yolo",
        ]
    );
}

#[test]
fn build_resume_argv_updates_policy_when_changed_at_runtime() {
    let invocation = Invocation {
        program: "vibe".to_owned(),
        raw_args: vec!["--trust".to_owned(), "--smart-approve".to_owned()],
    };
    let agent_config = AgentConfig {
        approval_policy: Some("smart-approve".to_owned()),
        trust_workspace: true,
        ..AgentConfig::default()
    };
    let argv = build_resume_argv(&ResumeSpec {
        invocation: &invocation,
        resumable_session_id: Some("33333333-3333-4333-8333-333333333333"),
        agent_config: &agent_config,
        start_model: &StartModel::default(),
        active_agent: Some("default"),
        active_policy: Some("ask"),
        default_agent: Some("default"),
        default_policy: Some("default"),
        session_bypass: false,
    });
    assert_eq!(
        argv,
        vec![
            "vibe",
            "--resume",
            "33333333-3333-4333-8333-333333333333",
            "--trust",
            "--approval-policy",
            "ask",
        ]
    );
}

#[test]
fn build_resume_argv_drops_launch_agent_and_policy_when_switched_to_default() {
    let invocation = Invocation {
        program: "vibe".to_owned(),
        raw_args: vec![
            "--agent".to_owned(),
            "plan".to_owned(),
            "--smart-approve".to_owned(),
        ],
    };
    let agent_config = AgentConfig {
        agent: Some("plan".to_owned()),
        approval_policy: Some("smart-approve".to_owned()),
        ..AgentConfig::default()
    };
    let argv = build_resume_argv(&ResumeSpec {
        invocation: &invocation,
        resumable_session_id: Some("sess-1"),
        agent_config: &agent_config,
        start_model: &StartModel::default(),
        active_agent: Some("default"),
        active_policy: Some("ask"),
        default_agent: Some("default"),
        default_policy: Some("ask"),
        session_bypass: false,
    });
    assert_eq!(argv, vec!["vibe", "--resume", "sess-1"]);
}

#[test]
fn build_resume_argv_drops_yolo_when_switched_away_from_auto_approve() {
    let invocation = Invocation {
        program: "vibe".to_owned(),
        raw_args: vec!["--yolo".to_owned()],
    };
    let agent_config = AgentConfig {
        auto_approve: true,
        ..AgentConfig::default()
    };

    // Switched back to the default policy: neither --yolo nor --approval-policy is emitted.
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &invocation,
            resumable_session_id: Some("sess-1"),
            agent_config: &agent_config,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("ask"),
            default_agent: Some("default"),
            default_policy: Some("ask"),
            session_bypass: false,
        }),
        vec!["vibe", "--resume", "sess-1"]
    );

    // Switched to another non-default policy: emit only the active policy, never --yolo too.
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &invocation,
            resumable_session_id: Some("sess-1"),
            agent_config: &agent_config,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("smart-approve"),
            default_agent: Some("default"),
            default_policy: Some("ask"),
            session_bypass: false,
        }),
        vec![
            "vibe",
            "--resume",
            "sess-1",
            "--approval-policy",
            "smart-approve",
        ]
    );
}

#[test]
fn build_resume_argv_drops_workdir_and_resolves_add_dir_from_workspace_roots() {
    let invocation = Invocation {
        program: "vibe".to_owned(),
        raw_args: vec![
            "--workdir".to_owned(),
            "sub".to_owned(),
            "--workdir=/other".to_owned(),
            "--add-dir".to_owned(),
            "../shared".to_owned(),
            "--add-dir=../more".to_owned(),
            "--trust".to_owned(),
        ],
    };
    let agent_config = AgentConfig {
        trust_workspace: true,
        workspace_roots: vec!["/x/shared".to_owned(), "/x/more".to_owned()],
        ..AgentConfig::default()
    };
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &invocation,
            resumable_session_id: Some("sess-1"),
            agent_config: &agent_config,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("ask"),
            default_agent: Some("default"),
            default_policy: Some("ask"),
            session_bypass: false,
        }),
        vec![
            "vibe",
            "--resume",
            "sess-1",
            "--trust",
            "--add-dir",
            "/x/shared",
            "--add-dir",
            "/x/more",
        ]
    );

    // When workspace_roots were cleared (e.g., adopting a session in another folder),
    // no raw --add-dir flag leaks through.
    let cleared = AgentConfig::default();
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &invocation,
            resumable_session_id: Some("sess-2"),
            agent_config: &cleared,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("ask"),
            default_agent: Some("default"),
            default_policy: Some("ask"),
            session_bypass: false,
        }),
        vec!["vibe", "--resume", "sess-2"]
    );
}

#[test]
fn build_resume_argv_omits_yolo_when_auto_approve_is_already_default() {
    let invocation = Invocation {
        program: "vibe".to_owned(),
        raw_args: vec!["--yolo".to_owned()],
    };
    let agent_config = AgentConfig {
        auto_approve: true,
        ..AgentConfig::default()
    };
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &invocation,
            resumable_session_id: Some("sess-1"),
            agent_config: &agent_config,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("auto-approve"),
            default_agent: Some("default"),
            default_policy: Some("auto-approve"),
            session_bypass: false,
        }),
        vec!["vibe", "--resume", "sess-1"]
    );
}

#[test]
fn build_resume_argv_keeps_yolo_when_session_bypass_active_under_non_yolo_policy() {
    let invocation = Invocation {
        program: "vibe".to_owned(),
        raw_args: vec!["-c".to_owned(), "--yolo".to_owned()],
    };
    let agent_config = AgentConfig {
        auto_approve: true,
        ..AgentConfig::default()
    };
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &invocation,
            resumable_session_id: Some("sess-1"),
            agent_config: &agent_config,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("ask"),
            default_agent: Some("default"),
            default_policy: Some("ask"),
            session_bypass: true,
        }),
        vec!["vibe", "--resume", "sess-1", "--yolo"]
    );

    // Without raw --yolo, falls back to canonical --auto-approve when policy is default,
    // and never emits both --approval-policy and --auto-approve when a non-default policy is active.
    let plain = Invocation::new("vibe");
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &plain,
            resumable_session_id: Some("sess-1"),
            agent_config: &agent_config,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("ask"),
            default_agent: Some("default"),
            default_policy: Some("ask"),
            session_bypass: true,
        }),
        vec!["vibe", "--resume", "sess-1", "--auto-approve"]
    );
    assert_eq!(
        build_resume_argv(&ResumeSpec {
            invocation: &plain,
            resumable_session_id: Some("sess-1"),
            agent_config: &agent_config,
            start_model: &StartModel::default(),
            active_agent: Some("default"),
            active_policy: Some("smart-approve"),
            default_agent: Some("default"),
            default_policy: Some("ask"),
            session_bypass: true,
        }),
        vec![
            "vibe",
            "--resume",
            "sess-1",
            "--approval-policy",
            "smart-approve",
        ]
    );
}
