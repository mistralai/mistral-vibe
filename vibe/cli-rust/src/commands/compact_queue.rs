//! A `/compact` typed during a turn: queued behind it, and a barrier for the prompts typed after it.

use std::sync::Arc;

use super::compact::start_compact;
use crate::app::{App, Severity, Status};
use crate::message_queue::{self, CompactBarrier, QueueItem};
use crate::server::{Client, GoalStatus};
use crate::transcript::local;

/// Transcript id of the queued `/compact` row.
const QUEUED_ROW: &str = "rs-queued-compact";

/// Queue `/compact` behind the running turn and the prompts queued before it; false when it cannot wait.
pub fn queue(app: &mut App, value: &str) -> bool {
    let busy = matches!(app.session.status, Status::Generating { .. }) || !app.queue.is_empty();
    let blocked = app.queue.paused
        || app.queue.compact.is_some()
        || message_queue::mutation_in_flight(app)
        || goal_running(app);
    if !busy || blocked || app.compacting {
        return false;
    }
    app.queue.compact = Some(CompactBarrier::Queued(value.to_owned()));
    local::add_pending_prompt(&mut app.view.transcript, QUEUED_ROW, value);
    true
}

/// Whether a new prompt waits behind the queued `/compact` or the compaction it started.
pub fn holds_prompts(app: &App) -> bool {
    app.queue.compact.is_some()
}

/// Whether a `/compact` waits for the queue ahead of it, so Ctrl+C can cancel it.
pub fn is_queued(app: &App) -> bool {
    matches!(app.queue.compact, Some(CompactBarrier::Queued(_)))
}

/// Whether `item` waits behind the barrier: never sent and not merged into an accepted prompt.
pub fn is_held(app: &App, item: &QueueItem) -> bool {
    !item.ever_sent && item.queue_item_id.is_none() && holds_prompts(app)
}

/// Start the queued `/compact` once the session is idle and no accepted prompt is ahead of it.
pub fn run_queued(app: &mut App, client: &Arc<Client>) {
    if !is_queued(app) || !idle(app) {
        return;
    }
    if goal_running(app) {
        return drop_queued(app, client, Some("a goal is running"));
    }
    let Some(CompactBarrier::Queued(value)) = app.queue.compact.replace(CompactBarrier::Running)
    else {
        return;
    };
    app.view.transcript.remove(QUEUED_ROW);
    start_compact(app, client, &value);
    if !app.compacting {
        release(app, client);
    }
}

/// End the barrier once its compaction settled, then send the prompts that waited for it.
pub fn release(app: &mut App, client: &Arc<Client>) {
    if app.queue.compact == Some(CompactBarrier::Running) {
        app.queue.compact = None;
    }
    message_queue::flush_pending(app, client);
}

/// Drop the queued `/compact` and send the prompts that waited for it; a `reason` tells the user why.
pub fn drop_queued(app: &mut App, client: &Arc<Client>, reason: Option<&str>) {
    if !is_queued(app) {
        return;
    }
    app.queue.compact = None;
    app.view.transcript.remove(QUEUED_ROW);
    if let Some(reason) = reason {
        let text = format!("The queued /compact was dropped: {reason}.");
        crate::ui::notice::show_sticky(app, Severity::Warning, &text);
    }
    message_queue::flush_pending(app, client);
}

/// Drop the queued `/compact` when no prompt waiting for it is newer; true when it did.
pub fn cancel_queued(app: &mut App) -> bool {
    let newer = app
        .queue
        .items
        .last()
        .is_some_and(|item| is_held(app, item));
    if newer || !is_queued(app) {
        return false;
    }
    app.queue.compact = None;
    app.view.transcript.remove(QUEUED_ROW);
    true
}

/// No turn runs or is about to start on either side, and nothing the server accepted waits.
fn idle(app: &App) -> bool {
    matches!(app.session.status, Status::Ready)
        && app.session.active_turn_id.is_none()
        && !app.session.take_back_sent
        && !app.queue.paused
        && !message_queue::interrupt_pending(app)
        && !app.queue.items.iter().any(|item| item.ever_sent)
}

/// An active goal starts its next turn by itself once a turn ends.
pub(crate) fn goal_running(app: &App) -> bool {
    crate::goal::status(app) == Some(GoalStatus::Active)
}
