//! OSC 7577 Program Resume Protocol state machine and terminal emission.

use std::io::Write;

use crate::app::{App, Status};
use crate::cli::StartModel;
use crate::event_loop::QuitReason;
use crate::invocation::{build_resume_argv, ResumeSpec};

pub mod encode;

pub use encode::{
    compute_mac, encode_clear, encode_report, has_control_char, EncodeError, ResumeToken,
    MAX_ARGV_ELEMENTS, MAX_SEQUENCE_BYTES,
};

/// Environment variable supplying the per-session OSC 7577 token.
pub const TOKEN_ENV: &str = "OSC7577_TOKEN";

/// Capture `OSC7577_TOKEN` once at process entry and scrub it from the process
/// environment so spawned children never inherit it.
pub fn capture_and_scrub_token() -> Option<ResumeToken> {
    crate::child_env::take_private_var(TOKEN_ENV).and_then(ResumeToken::parse)
}

/// True when stdout is a terminal that processes OSC 7577 reports instead of printing them.
pub fn supported() -> bool {
    crate::platform::vt_terminal()
}

/// The command and working directory currently reported to the terminal.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ResumeTarget {
    pub argv: Vec<String>,
    pub cwd: Option<String>,
}

/// Tracks OSC 7577 state so Vibe reports only on changes or terminal re-entry,
/// clears on unreportable transitions, and skips `clear` on terminal loss.
#[derive(Default)]
pub struct ProgramResume {
    token: Option<ResumeToken>,
    enabled: bool,
    last_reported: Option<ResumeTarget>,
    active_record: bool,
    resend: bool,
}

impl ProgramResume {
    /// Configure the captured token and terminal capability gate.
    pub fn configure(&mut self, token: Option<ResumeToken>, enabled: bool) {
        self.enabled = enabled && token.is_some();
        self.token = token;
        self.last_reported = None;
        self.active_record = false;
        self.resend = false;
    }

    /// True when OSC 7577 reporting is active for this session.
    pub fn is_enabled(&self) -> bool {
        self.enabled && self.token.is_some()
    }

    /// Mark the terminal's record stale so the next flush re-emits with a fresh
    /// timestamp (after `Ctrl+Z` suspend/resume or external editor exit).
    pub fn invalidate(&mut self) {
        self.resend = true;
    }

    /// Compute the OSC 7577 sequence to emit for `target`, if any.
    pub fn take_report(
        &mut self,
        target: Option<&ResumeTarget>,
        pid: u32,
        unix_time: u64,
    ) -> Option<String> {
        if !self.enabled {
            return None;
        }
        let token = self.token.as_ref()?;
        let Some(target) = target else {
            self.resend = false;
            self.last_reported = None;
            if !self.active_record {
                return None;
            }
            self.active_record = false;
            return encode_clear(pid, unix_time, token).ok();
        };
        if !self.resend && self.last_reported.as_ref() == Some(target) {
            return None;
        }
        self.resend = false;
        match encode_report(pid, unix_time, &target.argv, target.cwd.as_deref(), token) {
            Ok(sequence) => {
                self.last_reported = Some(target.clone());
                self.active_record = true;
                Some(sequence)
            }
            Err(_) => {
                self.last_reported = None;
                if !self.active_record {
                    return None;
                }
                self.active_record = false;
                encode_clear(pid, unix_time, token).ok()
            }
        }
    }

    /// Compute the exit `clear=1` sequence. Only user-initiated exits clear the
    /// record; `SIGHUP`, `SIGTERM`, and terminal loss keep it intact.
    pub fn take_shutdown_clear(
        &mut self,
        reason: QuitReason,
        pid: u32,
        unix_time: u64,
    ) -> Option<String> {
        if !self.enabled || !self.active_record || !reason.is_user_initiated() {
            return None;
        }
        let token = self.token.as_ref()?;
        self.active_record = false;
        self.last_reported = None;
        self.resend = false;
        encode_clear(pid, unix_time, token).ok()
    }
}

/// Derive the current `ResumeTarget` from live `App` state.
///
/// Returns `None` while startup has not attached a session or startup failed.
pub fn current_target(app: &App) -> Option<ResumeTarget> {
    if matches!(app.session.status, Status::Starting | Status::Failed) {
        return None;
    }
    let session_id = app.session.session_id.as_deref()?;
    let resumable_session_id =
        (app.session.session_log_enabled && app.session.session_persisted).then_some(session_id);
    let default_agent = non_empty(&app.session.startup_config.default_agent);
    let default_policy = non_empty(&app.session.startup_config.default_approval_policy);
    let active_agent = non_empty(&app.agents.active.name);
    let active_policy = non_empty(&app.agents.active_policy.name);

    // `--session-id` names the launch session only, not one `/clear` or the Sessions page started.
    let start_model = StartModel {
        session_id: (app.session.start_model.session_id.as_deref() == Some(session_id))
            .then(|| session_id.to_owned()),
        ..app.session.start_model.clone()
    };
    let argv = build_resume_argv(&ResumeSpec {
        invocation: &app.session.invocation,
        resumable_session_id,
        agent_config: &app.session.agent_config,
        start_model: &start_model,
        active_agent,
        active_policy,
        default_agent,
        default_policy,
        session_bypass: app.agents.force_bypass_tool_permissions,
    });
    let cwd = app.session.cwd.clone().filter(|dir| !dir.is_empty());
    Some(ResumeTarget { argv, cwd })
}

fn non_empty(value: &str) -> Option<&str> {
    (!value.is_empty()).then_some(value)
}

fn current_unix_time() -> u64 {
    (crate::clock::unix_now_seconds().max(1.0)) as u64
}

/// Compute the next OSC 7577 sequence to emit from live App state, if any.
pub fn take_flush(app: &mut App, pid: u32, unix_time: u64) -> Option<String> {
    if !app.program_resume.is_enabled() || app.server_closed {
        return None;
    }
    let target = current_target(app);
    app.program_resume
        .take_report(target.as_ref(), pid, unix_time)
}

/// Emit an OSC 7577 update if the resume command or cwd changed, or was invalidated.
pub fn flush(app: &mut App) {
    let Some(sequence) = take_flush(app, std::process::id(), current_unix_time()) else {
        return;
    };
    write_stdout(&sequence);
}

/// Emit `clear=1` on user-initiated exit; leave the record untouched on terminal loss.
pub fn shutdown(app: &mut App, reason: QuitReason) {
    let Some(sequence) =
        app.program_resume
            .take_shutdown_clear(reason, std::process::id(), current_unix_time())
    else {
        return;
    };
    write_stdout(&sequence);
}

fn write_stdout(sequence: &str) {
    let mut stdout = std::io::stdout().lock();
    let _ = stdout.write_all(sequence.as_bytes());
    let _ = stdout.flush();
}
