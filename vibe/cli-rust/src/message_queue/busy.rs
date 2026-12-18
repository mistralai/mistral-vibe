//! Busy or idle as the server's turns and queue say, and interrupts of work not started yet.

use super::QueueItem;
use crate::app::{App, Status};
use crate::operation::Kind;

/// Work the user interrupted before the server started it: its turn is interrupted when it starts.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Cancel {
    /// The queued prompt with this queue item id, or message id before its enqueue answer.
    Prompt(String),
    /// A turn started outside the queue, such as `/retry`'s whose `turn/start` is in flight.
    Unqueued,
}

/// The accepted head the server promotes on its own once no turn runs, an interrupted one included.
pub(super) fn promotion_candidate(app: &App) -> Option<String> {
    let head = app.queue.items.first()?;
    let id = head.queue_item_id.clone()?;
    let edited = super::edit_hold::holds_group(app, &head.server_message_id);
    (!app.queue.paused && app.session.active_turn_id.is_none() && !edited).then_some(id)
}

/// Whether the server will start a queued prompt without the user: one is being promoted, or the sent head waits for no one.
pub fn runs_next(app: &App) -> bool {
    if let Some(id) = app.queue.promoting.as_deref() {
        return !matches!(&app.queue.cancelled, Some(Cancel::Prompt(cancelled)) if cancelled == id);
    }
    app.queue
        .items
        .first()
        .is_some_and(|head| head.ever_sent && !app.queue.paused && !held(app, head))
}

/// Our edit hold stops its promotion, and an interrupted prompt runs only to be interrupted.
fn held(app: &App, item: &QueueItem) -> bool {
    super::edit_hold::holds_group(app, &item.server_message_id) || cancels(app, item)
}

fn cancels(app: &App, item: &QueueItem) -> bool {
    matches!(&app.queue.cancelled, Some(Cancel::Prompt(id))
        if *id == item.message_id || item.queue_item_id.as_deref() == Some(id.as_str()))
}

/// Once no turn runs and no operation or `!` command is in flight, be busy exactly while the server will start a queued prompt.
pub fn follow(app: &mut App) {
    if app.session.active_turn_id.is_some()
        || crate::operation::blocks(app)
        || crate::commands::gate::shell_in_flight(app)
    {
        return;
    }
    match (app.session.status, runs_next(app)) {
        (Status::Ready, true) => app.set_status(Status::Generating {
            since: crate::clock::now(),
        }),
        (Status::Generating { .. }, false) => app.set_status(Status::Ready),
        _ => {}
    }
    // The run reports once the session goes idle: a queue emptied or paused ends it too.
    crate::terminal_notifier::report_run(app);
}

/// Esc before the server started the work: interrupt it when its turn starts, never another one.
pub fn cancel_unstarted(app: &mut App) {
    let retrying = matches!(app.operation.as_ref().map(|op| op.kind), Some(Kind::Retry));
    app.queue.cancelled = Some(match app.queue.items.first() {
        Some(head) if !retrying => Cancel::Prompt(
            head.queue_item_id
                .clone()
                .unwrap_or_else(|| head.message_id.clone()),
        ),
        _ => Cancel::Unqueued,
    });
}

/// The prompt interrupted before its enqueue answer got its queue item id: the interrupt follows it.
pub(super) fn rekey_cancel(app: &mut App, message_id: &str, queue_item_id: &str) {
    if matches!(&app.queue.cancelled, Some(Cancel::Prompt(id)) if id == message_id) {
        app.queue.cancelled = Some(Cancel::Prompt(queue_item_id.to_owned()));
    }
}

/// Whether the turn that just started is the one the user interrupted; any start settles the interrupt.
pub fn take_cancel(app: &mut App, queue_item_id: Option<&str>, retrying: bool) -> bool {
    // The interrupt of a `/retry` whose answer named its turn waits for that turn, past any other.
    let unqueued = app.queue.cancelled == Some(Cancel::Unqueued);
    if unqueued && !retrying && crate::operation::retry_named(app) {
        return false;
    }
    match app.queue.cancelled.take() {
        None => false,
        Some(Cancel::Unqueued) => retrying || queue_item_id.is_none(),
        Some(Cancel::Prompt(id)) => {
            queue_item_id == Some(id.as_str())
                || app
                    .queue
                    .items
                    .iter()
                    .any(|item| item.message_id == id && item.queue_item_id.is_none())
        }
    }
}

/// The `/retry` Esc interrupted ended without starting: no later turn inherits its interrupt.
pub fn drop_unqueued_cancel(app: &mut App) {
    if app.queue.cancelled == Some(Cancel::Unqueued) {
        give_up_cancel(app);
    }
}

/// A held queue starts nothing on its own: the interrupted prompt runs normally once the user resumes it.
pub(super) fn give_up_prompt_cancel(app: &mut App) {
    if matches!(app.queue.cancelled, Some(Cancel::Prompt(_))) {
        give_up_cancel(app);
    }
}

/// The interrupted work will never start: mount the marker its take-back skipped.
pub(super) fn give_up_cancel(app: &mut App) {
    if app.queue.cancelled.take().is_some() {
        crate::rewind::give_up_take_back(app);
        crate::commands::retry::drop_pending_interrupt(app);
    }
}
