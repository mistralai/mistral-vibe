//! A rewind refused while background processes run: list them and offer to stop them to rewind.

use std::sync::Arc;

use super::{request::rewind, Event, Step};
use crate::app::App;
use crate::server::{Client, RpcError};

/// `data.reason` of a rewind refused for running processes (`vibe/app_server/_harness_errors.py`).
const REASON: &str = "background_processes_running";

/// The commands a refused rewind names in `data.details.processes`, or `None` for any other refusal.
pub(super) fn running_commands(error: &RpcError) -> Option<Vec<String>> {
    let data = error.data.as_ref()?;
    if data["reason"] != REASON {
        return None;
    }
    let commands: Vec<String> = data["details"]["processes"]
        .as_array()?
        .iter()
        .filter_map(|process| process["command"].as_str())
        .map(str::to_owned)
        .collect();
    (!commands.is_empty()).then_some(commands)
}

/// Ask to stop `commands`, or show the refusal when the panel moved on from `entry_id`.
pub(super) fn ask(
    app: &mut App,
    entry_id: &str,
    inplace: bool,
    commands: Vec<String>,
    message: String,
) {
    app.rewind.sending = false;
    if !app.rewind.open || app.rewind.entry_id.as_deref() != Some(entry_id) {
        return super::apply_event(app, Event::Failed(message));
    }
    app.rewind.step = Step::StopProcesses;
    app.rewind.inplace = inplace;
    app.rewind.processes = commands;
    app.rewind.list.highlight(0);
}

/// Re-send the refused rewind, stopping the processes first.
pub(super) fn confirm(app: &mut App, client: &Arc<Client>) {
    let Some(entry_id) = app.rewind.entry_id.clone() else {
        return;
    };
    let (restore_files, inplace) = (app.rewind.restore_files, app.rewind.inplace);
    app.rewind.sending = rewind(app, client, entry_id, restore_files, inplace, true);
}

/// Back to the persistence step, on the choice that was refused.
pub(super) fn back(app: &mut App) {
    app.rewind.step = Step::Persistence;
    app.rewind.processes.clear();
    app.rewind.list.highlight(usize::from(!app.rewind.inplace));
}
