//! User-facing CLI invocation detection and resume command reconstruction.

mod raw_flags;

use std::ffi::{OsStr, OsString};
use std::path::Path;

use crate::cli::StartModel;
use crate::server::AgentConfig;
use raw_flags::{normalize_program, parse_raw_flags, RawFlagKind};

/// Environment variable set by wrapper launchers (`vibe/cli/launcher.py`) to
/// preserve the user-facing executable name or path across `exec`.
pub const INVOCATION_BIN_ENV: &str = "VIBE_INVOCATION_BIN";

/// How the CLI was invoked, used when constructing commands that re-launch Vibe.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Invocation {
    /// Bare command name (such as `"vibe"`) or absolute executable path.
    pub program: String,
    /// Original CLI arguments after `argv[0]`, preserved so resume commands keep
    /// the caller's flag order and spelling when runtime state has not diverged.
    pub raw_args: Vec<String>,
}

impl Default for Invocation {
    fn default() -> Self {
        Self::new("vibe")
    }
}

impl Invocation {
    /// Construct an `Invocation` from a resolved program name or path with no raw args.
    pub fn new(program: impl Into<String>) -> Self {
        Self {
            program: program.into(),
            raw_args: Vec::new(),
        }
    }

    /// Detect the user-facing invocation command at startup.
    pub fn detect(invocation_cwd: Option<&Path>) -> Self {
        let env_bin = crate::child_env::take_private_var(INVOCATION_BIN_ENV);
        let mut args = std::env::args_os();
        let argv0 = args.next();
        let raw_args: Vec<OsString> = args.collect();
        let current_exe = std::env::current_exe().ok();
        let mut invocation = Self::resolve(
            env_bin.as_deref(),
            argv0.as_deref(),
            invocation_cwd,
            current_exe.as_deref(),
        );
        invocation.raw_args = raw_args
            .into_iter()
            .map(|arg| arg.to_string_lossy().into_owned())
            .collect();
        invocation
    }

    /// Resolve a bare command name or absolute executable path from launcher
    /// hint, `argv[0]`, launch cwd, and `current_exe`.
    pub fn resolve(
        env_bin: Option<&str>,
        argv0: Option<&OsStr>,
        invocation_cwd: Option<&Path>,
        current_exe: Option<&Path>,
    ) -> Self {
        if let Some(raw) = env_bin.filter(|value| !value.trim().is_empty()) {
            if let Some(program) = normalize_program(raw, invocation_cwd) {
                return Self::new(program);
            }
        }
        if let Some(raw) = argv0.and_then(OsStr::to_str).filter(|s| !s.is_empty()) {
            if let Some(program) = normalize_program(raw, invocation_cwd) {
                return Self::new(program);
            }
        }
        if let Some(exe) = current_exe.and_then(Path::to_str).filter(|s| !s.is_empty()) {
            if Path::new(exe).is_absolute() {
                return Self::new(exe);
            }
        }
        Self::default()
    }
}

/// Session parameters needed to build a resume argv.
pub struct ResumeSpec<'a> {
    pub invocation: &'a Invocation,
    pub resumable_session_id: Option<&'a str>,
    pub agent_config: &'a AgentConfig,
    pub start_model: &'a StartModel,
    pub active_agent: Option<&'a str>,
    pub active_policy: Option<&'a str>,
    pub default_agent: Option<&'a str>,
    pub default_policy: Option<&'a str>,
    /// True when the app server reports a session-wide tool-permission bypass
    /// (e.g. continuing or resuming a session with --yolo under a non-YOLO policy).
    pub session_bypass: bool,
}

/// Reconstruct the argv to reopen the current interactive session.
///
/// When `resumable_session_id` is `Some`, emits `--resume <id>` and omits
/// startup-only `--model`/`--thinking` (which the CLI rejects alongside
/// `--resume`). Preserves the caller's original flag order and spelling
/// (`--flag=val`, `--smart-approve`, `--yolo`) when those flags still match the
/// active runtime configuration, so terminal verifiers comparing against the
/// launched command line see an exact flag match.
pub fn build_resume_argv(spec: &ResumeSpec<'_>) -> Vec<String> {
    let mut argv = vec![spec.invocation.program.clone()];
    let resuming = spec.resumable_session_id.filter(|id| !id.is_empty());
    if let Some(session_id) = resuming {
        argv.push("--resume".to_owned());
        argv.push(session_id.to_owned());
    }
    let effective_agent = effective_override(
        spec.active_agent,
        spec.default_agent,
        spec.agent_config.agent.as_deref(),
    );
    let effective_policy = effective_override(
        spec.active_policy,
        spec.default_policy,
        spec.agent_config.approval_policy.as_deref(),
    );
    let active_policy_is_auto_approve = match spec.active_policy.filter(|name| !name.is_empty()) {
        Some(policy) => {
            (policy == "auto-approve" && Some(policy) != spec.default_policy) || spec.session_bypass
        }
        None => spec.agent_config.auto_approve || spec.session_bypass,
    };
    let mut emitted = EmittedFlags::default();
    for flag in parse_raw_flags(&spec.invocation.raw_args) {
        match flag.kind {
            RawFlagKind::Model if resuming.is_none() => {
                argv.extend(flag.tokens);
                emitted.model = true;
            }
            RawFlagKind::Thinking if resuming.is_none() => {
                argv.extend(flag.tokens);
                emitted.thinking = true;
            }
            RawFlagKind::Agent(value) if effective_agent == Some(value.as_str()) => {
                argv.extend(flag.tokens);
                emitted.agent = true;
            }
            RawFlagKind::ApprovalPolicy(value) if effective_policy == Some(value.as_str()) => {
                argv.extend(flag.tokens);
                emitted.policy = true;
            }
            RawFlagKind::SmartApprove if effective_policy == Some("smart-approve") => {
                argv.extend(flag.tokens);
                emitted.policy = true;
            }
            RawFlagKind::AutoApprove if active_policy_is_auto_approve => {
                argv.extend(flag.tokens);
                emitted.policy = true;
            }
            RawFlagKind::EnabledTool => {
                argv.extend(flag.tokens);
                emitted.enabled_tools = true;
            }
            RawFlagKind::DisabledTool => {
                argv.extend(flag.tokens);
                emitted.disabled_tools = true;
            }
            RawFlagKind::Trust if spec.agent_config.trust_workspace => {
                argv.extend(flag.tokens);
                emitted.trust = true;
            }
            _ => {}
        }
    }
    append_missing_canonical(
        &mut argv,
        spec,
        resuming.is_some(),
        effective_agent,
        effective_policy,
        active_policy_is_auto_approve,
        &emitted,
    );
    argv
}

fn effective_override<'a>(
    active: Option<&'a str>,
    default: Option<&'a str>,
    configured: Option<&'a str>,
) -> Option<&'a str> {
    match active.filter(|name| !name.is_empty()) {
        Some(name) if Some(name) == default => None,
        Some(name) => Some(name),
        None => configured.filter(|name| !name.is_empty()),
    }
}

#[derive(Default)]
struct EmittedFlags {
    model: bool,
    thinking: bool,
    agent: bool,
    policy: bool,
    enabled_tools: bool,
    disabled_tools: bool,
    trust: bool,
}

fn append_missing_canonical(
    argv: &mut Vec<String>,
    spec: &ResumeSpec<'_>,
    resuming: bool,
    effective_agent: Option<&str>,
    effective_policy: Option<&str>,
    active_policy_is_auto_approve: bool,
    emitted: &EmittedFlags,
) {
    let push_pair = |argv: &mut Vec<String>, flag: &str, value: &str| {
        argv.push(flag.to_owned());
        argv.push(value.to_owned());
    };
    if !resuming {
        if !emitted.model {
            if let Some(model) = spec.start_model.model.as_deref().filter(|m| !m.is_empty()) {
                push_pair(argv, "--model", model);
            }
        }
        if !emitted.thinking {
            if let Some(thinking) = spec
                .start_model
                .thinking
                .as_deref()
                .filter(|t| !t.is_empty())
            {
                push_pair(argv, "--thinking", thinking);
            }
        }
        // Unsaved yet: reopen it under the same ID, as its launcher knows it.
        if let Some(session_id) = spec.start_model.session_id.as_deref() {
            push_pair(argv, "--session-id", session_id);
        }
    }
    if !emitted.agent {
        if let Some(agent) = effective_agent {
            push_pair(argv, "--agent", agent);
        }
    }
    if !emitted.policy {
        if let Some(policy) = effective_policy {
            push_pair(argv, "--approval-policy", policy);
        } else if active_policy_is_auto_approve {
            argv.push("--auto-approve".to_owned());
        }
    }
    if !emitted.enabled_tools {
        for tool in &spec.agent_config.enabled_tools {
            push_pair(argv, "--enabled-tools", tool);
        }
    }
    if !emitted.disabled_tools {
        for tool in &spec.agent_config.disabled_tools {
            push_pair(argv, "--disabled-tools", tool);
        }
    }
    if !emitted.trust && spec.agent_config.trust_workspace {
        argv.push("--trust".to_owned());
    }
    for dir in &spec.agent_config.workspace_roots {
        push_pair(argv, "--add-dir", dir);
    }
}
