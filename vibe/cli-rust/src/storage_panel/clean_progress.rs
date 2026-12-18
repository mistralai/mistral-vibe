//! Live progress and cancellation for an in-flight `storage/leftovers/clean`.

use std::sync::Arc;

use super::{leftovers, request};
use crate::app::App;
use crate::server::{Client, StorageLeftoversCleanProgress, StorageSnapshot};
use crate::utils::text::thousands;

/// Per-run progress and cancellation tracking held on `leftovers::Pending`.
pub(super) struct Tracker {
    pub operation_id: String,
    pub cancelling: bool,
    pub finishing: bool,
    pub last_busy: String,
}

impl Tracker {
    pub fn new(operation_id: String, initial_busy: String) -> Self {
        Self {
            operation_id,
            cancelling: false,
            finishing: false,
            last_busy: initial_busy,
        }
    }
}

/// Whether the active leftover cleanup can be cancelled with `c`.
pub fn cancellable(app: &App) -> bool {
    app.storage
        .cleanup
        .as_ref()
        .is_some_and(|p| !p.progress.cancelling && !p.progress.finishing)
}

/// Apply one `storage/leftovers/clean/progress` notification to the busy line.
pub fn on_progress(app: &mut App, params: &serde_json::Value) {
    let progress: StorageLeftoversCleanProgress = crate::utils::json::read(params);
    let Some(pending) = app.storage.cleanup.as_mut() else {
        return;
    };
    if pending.progress.operation_id != progress.operation_id {
        return;
    }
    pending.progress.finishing = progress.phase == "finishing";
    let busy = format_busy(&progress, app.storage.usage.snapshot.as_ref());
    pending.progress.last_busy = busy.clone();
    if !pending.progress.cancelling || pending.progress.finishing {
        app.storage.busy = Some(busy);
    }
}

/// Request cancellation of the active leftover cleanup; ignored if already cancelling or finishing.
pub(super) fn cancel(app: &mut App, client: &Arc<Client>) {
    let Some(pending) = app.storage.cleanup.as_mut() else {
        return;
    };
    if pending.progress.cancelling || pending.progress.finishing {
        return;
    }
    pending.progress.cancelling = true;
    let operation_id = pending.progress.operation_id.clone();
    app.storage.busy = Some("Cancelling cleanup…".to_owned());
    request::cancel_clean(app, client, operation_id);
}

/// Handle `storage/leftovers/clean/cancel` answer for `operation_id`; stale answers are ignored.
pub(super) fn cancel_result(app: &mut App, operation_id: &str, result: Result<bool, String>) {
    let Some(pending) = app.storage.cleanup.as_mut() else {
        return;
    };
    if pending.progress.operation_id != operation_id {
        return;
    }
    match result {
        Ok(true) => {}
        Ok(false) => {
            pending.progress.cancelling = false;
            app.storage.busy = Some(pending.progress.last_busy.clone());
        }
        Err(error) => {
            pending.progress.cancelling = false;
            app.storage.busy = Some(pending.progress.last_busy.clone());
            crate::notices::failed(app, &format!("Failed to cancel cleanup: {error}"));
        }
    }
}

/// Short busy status line for the panel footer during leftover cleanup.
pub fn format_busy(
    progress: &StorageLeftoversCleanProgress,
    snapshot: Option<&StorageSnapshot>,
) -> String {
    if progress.phase == "finishing" {
        return "Freeing disk space…".to_owned();
    }
    let name = progress
        .item_id
        .as_deref()
        .map(|id| leftovers::kept_name(id, snapshot))
        .unwrap_or_default();
    let position = match (progress.item_index, progress.item_count) {
        (idx, total) if idx > 0 && total > 0 => format!(" {}/{}", idx.min(total), total),
        _ => String::new(),
    };
    if progress.phase == "removing" {
        return match name.is_empty() {
            true => format!("Removing{position}…"),
            false => format!("Removing{position}: {name}…"),
        };
    }
    let count = match progress.entries_checked {
        0 => String::new(),
        1 => " (1 file checked)".to_owned(),
        n => format!(" ({} files checked)", thousands(n)),
    };
    match name.is_empty() {
        true => format!("Checking{position}{count}…"),
        false => format!("Checking{position}: {name}{count}…"),
    }
}
