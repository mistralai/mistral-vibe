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
    let interrupted = shell_index(app, operation_id)
        .is_some_and(|index| app.session.shell_operations[index].interrupt_requested);
    if interrupted || status == Some("cancelled") {
        return Some(ProgramState::Idle);
    }
    if failed || status == Some("failed") {
        return Some(ProgramState::Error);
    }
    (status == Some("completed")).then_some(ProgramState::Done)
}

fn shell_index(app: &crate::app::App, operation_id: &str) -> Option<usize> {
    app.session
        .shell_operations
        .iter()
        .position(|op| op.id == operation_id)
}

pub fn shell_completed(app: &mut crate::app::App, operation_id: &str, failed: bool) {
    let Some(index) = shell_index(app, operation_id) else {
        return;
    };
    let Some(state) = shell_outcome(app, operation_id, failed) else {
        let missing = app.view.transcript.entry_raw(operation_id).is_none();
        let op = &mut app.session.shell_operations[index];
        if op.entry_left_out && missing {
            remove_shell(app, index);
            return;
        }
        op.rpc_completed = true;
        return;
    };
    if !superseded(app, index) {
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
        app.terminal_notifier.remember_completion(state);
    }
    remove_shell(app, index);
}

/// A turn that started after the command began is a later job: its start cleared outcomes, so the command reports none.
fn superseded(app: &crate::app::App, index: usize) -> bool {
    let active = app.session.active_turn_id.as_deref();
    active.is_some() && active != app.session.shell_operations[index].turn_id.as_deref()
}

fn remove_shell(app: &mut crate::app::App, index: usize) {
    app.session.shell_operations.remove(index);
    if app.session.shell_operations.is_empty() {
        shells_ended(app);
    }
}

/// The last `!` command ended: it hands the line back, and a busy state the queue held while it ran settles.
fn shells_ended(app: &mut crate::app::App) {
    app.view.command_loading = false;
    // The next turn's start, not the command's end, makes the session busy again: the server may hold the queue instead.
    if matches!(app.session.status, crate::app::Status::Generating { .. }) {
        crate::message_queue::follow(app);
    }
}

pub fn shell_completed_with_error(
    app: &mut crate::app::App,
    operation_id: &str,
    error: Option<&str>,
) {
    let reports = shell_index(app, operation_id).is_some_and(|index| !superseded(app, index));
    shell_completed(app, operation_id, error.is_some());
    if reports {
        if let Some(error) = error {
            app.terminal_notifier.set_error_message(error);
        }
    }
}

pub fn reset_shell(app: &mut crate::app::App) {
    if !app.session.shell_operations.is_empty() {
        app.view.command_loading = false;
    }
    app.session.shell_operations.clear();
}

pub fn shell_history_updated(app: &mut crate::app::App) {
    let answered: Vec<String> = app
        .session
        .shell_operations
        .iter()
        .filter(|op| op.rpc_completed)
        .map(|op| op.id.clone())
        .collect();
    for id in answered {
        shell_completed(app, &id, false);
    }
}

/// After a session read: a `!` command already answered whose entry is older than the read's
/// history page gets no final entry, so its loader ends here, with no outcome to report. One
/// still running is not in the read either (the server reads only recorded entries), and its
/// later updates patch an entry no row holds: its answer ends the loader.
pub fn shell_left_out_of_read(app: &mut crate::app::App) {
    let before = app.session.shell_operations.len();
    let transcript = &app.view.transcript;
    app.session.shell_operations.retain_mut(|op| {
        if transcript.entry_raw(&op.id).is_some() {
            return true;
        }
        op.entry_left_out = true;
        !op.rpc_completed
    });
    if before > 0 && app.session.shell_operations.is_empty() {
        shells_ended(app);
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
