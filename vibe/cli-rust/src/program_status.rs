//! OSC 7501 reports.

use base64::{engine::general_purpose::STANDARD, Engine};

pub mod detection;

pub fn reports_enabled() -> bool {
    crate::platform::vt_terminal()
}

pub fn probe_supported() -> bool {
    probe_allowed(cfg!(windows), reports_enabled())
}

/// A Windows console passes the reply on as plain keys, which the input filter cannot tell from typing.
pub fn probe_allowed(windows: bool, reports: bool) -> bool {
    !windows && reports
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProgramState {
    Idle,
    Working,
    Done,
    Error,
    Blocked(BlockedKind),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BlockedKind {
    Permission,
    Question,
}

pub fn shell_outcome(
    app: &crate::app::App,
    operation_id: &str,
    failed: bool,
) -> Option<ProgramState> {
    // _shell.py::shell_effect_state reports nonzero exits in the effect, not the RPC.
    let status = app
        .view
        .transcript
        .entry_raw(operation_id)
        .and_then(|entry| entry.pointer("/state/status"))
        .and_then(serde_json::Value::as_str);
    if app.session.shell_interrupt_requested || status == Some("cancelled") {
        return Some(ProgramState::Idle);
    }
    if failed || status == Some("failed") {
        return Some(ProgramState::Error);
    }
    (status == Some("completed")).then_some(ProgramState::Done)
}

pub fn shell_completed(app: &mut crate::app::App, operation_id: &str, failed: bool) {
    if app.session.shell_operation_id.as_deref() != Some(operation_id) {
        return;
    }
    let Some(state) = shell_outcome(app, operation_id, failed) else {
        if app.session.shell_entry_left_out && app.view.transcript.entry_raw(operation_id).is_none()
        {
            reset_shell(app);
            return;
        }
        app.session.shell_rpc_completed = true;
        return;
    };
    if state == ProgramState::Error {
        let message = app
            .view
            .transcript
            .entry_raw(operation_id)
            .and_then(|entry| entry.pointer("/state/error/message"))
            .and_then(serde_json::Value::as_str)
            .unwrap_or("Shell command failed")
            .to_owned();
        app.terminal_notifier.set_error_message(&message);
    }
    reset_shell(app);
    app.terminal_notifier.remember_completion(state);
}

pub fn shell_completed_with_error(
    app: &mut crate::app::App,
    operation_id: &str,
    error: Option<&str>,
) {
    let current = app.session.shell_operation_id.as_deref() == Some(operation_id);
    shell_completed(app, operation_id, error.is_some());
    if current {
        if let Some(error) = error {
            app.terminal_notifier.set_error_message(error);
        }
    }
}

pub fn reset_shell(app: &mut crate::app::App) {
    if app.session.shell_operation_id.take().is_some() {
        app.view.command_loading = false;
    }
    app.session.shell_started_at = None;
    app.session.shell_request_started = false;
    app.session.shell_rpc_completed = false;
    app.session.shell_entry_left_out = false;
    app.session.shell_interrupt_requested = false;
}

pub fn shell_history_updated(app: &mut crate::app::App) {
    if app.session.shell_rpc_completed {
        if let Some(id) = app.session.shell_operation_id.clone() {
            shell_completed(app, &id, false);
        }
    }
}

/// After a session read: a `!` command already answered whose entry is older than the read's
/// history page gets no final entry, so its loader ends here, with no outcome to report. One
/// still running is not in the read either (the server reads only recorded entries), and its
/// later updates patch an entry no row holds: its answer ends the loader.
pub fn shell_left_out_of_read(app: &mut crate::app::App) {
    let Some(id) = app.session.shell_operation_id.as_deref() else {
        return;
    };
    if app.view.transcript.entry_raw(id).is_some() {
        return;
    }
    if app.session.shell_rpc_completed {
        reset_shell(app);
    } else {
        app.session.shell_entry_left_out = true;
    }
}

fn sanitize_message(msg: &str) -> String {
    let mut message = String::new();
    for ch in msg
        .chars()
        .map(|ch| match ch {
            '\n' | '\r' | '\t' => ' ',
            _ => ch,
        })
        .filter(|ch| !ch.is_control())
    {
        if message.len() + ch.len_utf8() > 2048 {
            break;
        }
        message.push(ch);
    }
    message
}

pub fn encode_report(state: ProgramState, msg: &str) -> String {
    let name = match state {
        ProgramState::Idle => "idle",
        ProgramState::Working => "working",
        ProgramState::Done => "done",
        ProgramState::Error => "error",
        ProgramState::Blocked(BlockedKind::Permission) => "blocked:kind=permission",
        ProgramState::Blocked(BlockedKind::Question) => "blocked:kind=question",
    };
    let mut report = format!("\x1b]7501;state={name}");
    report.push_str(":app=vibe");
    let msg = sanitize_message(msg);
    if !msg.is_empty() {
        report.push_str(":msg=");
        report.push_str(&STANDARD.encode(msg));
    }
    report.push_str("\x1b\\");
    report
}
