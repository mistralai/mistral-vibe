//! Manual `!` command dispatch through the app-server shell resource.

use std::sync::Arc;

use crate::app::{App, Severity, Status};
use crate::clock::UiInstant;
use crate::commands::CommandEvent;
use crate::server::{method, Client, SessionShellCommandParams, ShellCommandAction};
use crate::ui::loading::{LoadingAnim, COMMAND_LOADING_STATUS, SHELL_LOADING_STATUS};

use super::submission::{clear_and_remember, new_message_id, NOTICE_TIMEOUT_SECS};

/// Shown when a running turn kept a command's output from the model.
pub const LEFT_OUT_OF_CONTEXT: &str = "Output not added to context — the agent is running.";

/// One running `!` command, tracked by its operation id.
#[derive(Clone, Debug)]
pub struct ShellOperation {
    pub id: String,
    /// When it started, for the loader elapsed time.
    pub started_at: UiInstant,
    /// Whether the run frame has been handed to the app-server writer.
    pub request_started: bool,
    /// RPC settled before the final shell effect reached the transcript.
    pub rpc_completed: bool,
    /// A session read replaced the rows without its entry, so its answer ends it.
    pub entry_left_out: bool,
    /// An interrupt pressed before the run frame was sent, replayed once it is safe.
    pub interrupt_requested: bool,
    /// The turn running when it started: a later turn's start clears outcomes, so it supersedes this one's.
    pub turn_id: Option<String>,
}

impl ShellOperation {
    pub fn new(id: impl Into<String>) -> Self {
        Self {
            id: id.into(),
            started_at: crate::clock::now(),
            request_started: false,
            rpc_completed: false,
            entry_left_out: false,
            interrupt_requested: false,
            turn_id: None,
        }
    }
}

/// Run `command` now: the gate in `submit` let it through.
pub fn run(app: &mut App, client: &Arc<Client>, command: String, value: &str) {
    if !can_start(app) {
        return;
    }
    clear_and_remember(app, value);
    start(app, client, command);
}

pub(super) fn can_start(app: &App) -> bool {
    app.session.session_id.is_some() && app.command_tx.is_some()
}

pub(super) fn start(app: &mut App, client: &Arc<Client>, command: String) {
    let (Some(session_id), Some(tx)) = (app.session.session_id.clone(), app.command_tx.clone())
    else {
        return;
    };
    // The first `!` outside a turn takes the loading line; a turn or an earlier `!` keeps it.
    let owns_line = app.session.shell_operations.is_empty()
        && !matches!(app.session.status, Status::Generating { .. });
    app.begin_command_loading(COMMAND_LOADING_STATUS);
    if owns_line {
        app.terminal_notifier.clear_outcome();
    }
    let operation_id = new_message_id();
    let mut operation = ShellOperation::new(operation_id.clone());
    operation.turn_id = app.session.active_turn_id.clone();
    app.session.shell_operations.push(operation);
    if owns_line {
        app.view.loading.set_label(SHELL_LOADING_STATUS);
    }
    let client = client.clone();
    crate::work::spawn(async move {
        let params = SessionShellCommandParams {
            session_id,
            command: Some(command),
            cwd: None,
            timeout_seconds: None,
            operation_id: Some(operation_id.clone()),
            action: ShellCommandAction::Run,
        };
        let (error, context_injected) = match serde_json::to_value(params) {
            Ok(value) => match client.request(method::SESSION_SHELL_COMMAND, value).await {
                Ok(response) => (None, injected(&response)),
                Err(error) => (Some(format!("Command failed: {error}")), true),
            },
            Err(error) => (Some(format!("Command failed: {error}")), true),
        };
        crate::input::deliver(
            Some(tx),
            CommandEvent::ShellCompleted {
                operation_id,
                error,
                context_injected,
            },
        )
        .await;
    });
}

/// An older server leaves `contextInjected` out: it always injects.
fn injected(response: &serde_json::Value) -> bool {
    response
        .get("contextInjected")
        .and_then(serde_json::Value::as_bool)
        .unwrap_or(true)
}

/// The command answered: settle it, and say so when a running turn kept its output from the model.
/// A reply for a command no longer tracked (the session switched) says nothing.
pub fn completed(app: &mut App, operation_id: &str, error: Option<&str>, context_injected: bool) {
    let current = app
        .session
        .shell_operations
        .iter()
        .any(|op| op.id == operation_id);
    crate::program_status::shell_completed_with_error(app, operation_id, error);
    if current && !context_injected {
        crate::ui::notice::show(
            app,
            Severity::Warning,
            LEFT_OUT_OF_CONTEXT,
            NOTICE_TIMEOUT_SECS,
        );
    }
}

/// The `!` commands still running take the loading line a turn leaves.
pub fn take_loading_line(app: &mut App) {
    if app.session.shell_operations.is_empty() {
        return;
    }
    app.view.loading = LoadingAnim::default();
    app.view.loading.set_label(SHELL_LOADING_STATUS);
    app.view.command_loading = true;
}

/// Whether Esc and Ctrl+C interrupt the `!` commands: a running turn owns the line and takes them first.
pub fn interruptible(app: &App) -> bool {
    !app.session.shell_operations.is_empty()
        && !matches!(app.session.status, Status::Generating { .. })
}

/// Interrupt every running `!` command.
pub fn interrupt(app: &mut App, client: &Arc<Client>) {
    let mut started = Vec::new();
    for op in &mut app.session.shell_operations {
        if op.request_started {
            started.push(op.id.clone());
        } else {
            op.interrupt_requested = true;
        }
    }
    for id in started {
        send_interrupt(app, client, id);
    }
}

pub fn apply_started(app: &mut App, client: &Arc<Client>, operation_id: &str) {
    let Some(op) = app
        .session
        .shell_operations
        .iter_mut()
        .find(|op| op.id == operation_id)
    else {
        return;
    };
    op.request_started = true;
    if std::mem::take(&mut op.interrupt_requested) {
        send_interrupt(app, client, operation_id.to_owned());
    }
}

fn send_interrupt(app: &App, client: &Arc<Client>, operation_id: String) {
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let client = client.clone();
    crate::work::spawn(async move {
        let params = SessionShellCommandParams {
            session_id,
            command: None,
            cwd: None,
            timeout_seconds: None,
            operation_id: Some(operation_id),
            action: ShellCommandAction::Interrupt,
        };
        if let Ok(value) = serde_json::to_value(params) {
            let _ = client.request(method::SESSION_SHELL_COMMAND, value).await;
        }
    });
}
