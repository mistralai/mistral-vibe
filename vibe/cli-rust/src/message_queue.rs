//! The app-server prompt queue: accepted prompts, their edits and removals.

mod busy;
mod edit;
mod edit_hold;
mod events;
mod images;
mod prompt;
mod replacement;
mod requests;
mod selection;
mod snapshot;
mod state;
mod steering;

pub use busy::{cancel_unstarted, drop_unqueued_cancel, follow, runs_next, take_cancel, Cancel};
pub use edit::{replace_selected, save_edit};
pub use edit_hold::abandon as abandon_edit_hold;
pub use events::{apply_event, QueueEvent, ReplacementOutcome};
pub use images::merge_edit_images;
pub use prompt::Prompt;
pub use requests::{
    append_held, enqueue_prompt, flush_pending, has_removable, pop_last, remove_selected, requeue,
    resume, take_held,
};
pub use selection::{
    confirm_consumed_edit, edit_selected, end_edit, enter, exit, finish_consumed_edit,
    handle_selection_key, is_available, mode_hints, select_newer, select_older,
};
pub use snapshot::{adopt, sync};
pub(crate) use steering::flush_deferred;
pub use steering::{
    can_steer, defer_prompt, history_added as steering_history_added, mutation_in_flight,
    reconcile_snapshot, steer_pending,
};

use crate::app::App;

/// A prompt the server accepted and has not promoted to a turn yet.
pub struct QueueItem {
    /// Server queue id, `None` until the enqueue answer lands.
    pub queue_item_id: Option<String>,
    /// Transcript entry id of the queued message; the UI's stable identity for
    /// this prompt.
    pub message_id: String,
    /// User-entry id of the server queue item carrying this prompt.
    pub server_message_id: String,
    /// Its text, images and plugins, marked on every send.
    pub prompt: Prompt,
    /// Mention stats of the sent revision, reported once the prompt runs.
    pub mentions: Option<serde_json::Value>,
    /// Whether this prompt's current content is part of the server queue item.
    pub sent: bool,
    /// Whether any revision was sent or is being sent under this message id.
    pub ever_sent: bool,
    /// Desired revision of this prompt's server item.
    pub revision: u64,
    /// Whether a replace request for this prompt's server item is in flight.
    pub replacing: bool,
    /// Typed after a queued `/compact`: it waits for that compaction to end.
    pub behind_compact: bool,
}

/// A prompt typed while a queue mutation was in flight, sent once it settles.
pub(crate) struct DeferredPrompt {
    pub prompt: Prompt,
    /// Typed on a held queue: sending it releases the queue, like a direct prompt.
    pub releases: bool,
}

impl QueueItem {
    fn mark_sent(&mut self) {
        self.sent = true;
        self.ever_sent = true;
    }
}

#[derive(Clone, Copy)]
enum ConsumedEdit {
    AwaitingConfirmation { position: usize },
    Confirmed { position: usize },
}

/// Render and edit the app server's accepted prompt queue.
#[derive(Default)]
pub struct QueueController {
    /// Queued prompts in FIFO order; the oldest is promoted first.
    pub items: Vec<QueueItem>,
    /// Queue item currently being atomically transferred into the active turn.
    pub(crate) steering: Option<String>,
    /// A steer waiting for this prompt's replace, by server id, and the turn it targets.
    pub(crate) steer_after_replace: Option<(String, String)>,
    /// One prompt submitted while a queue mutation is in flight, and whether the queue was held then.
    pub(crate) deferred_prompt: Option<DeferredPrompt>,
    /// Whether the server holds the queue until the user resumes it.
    pub paused: bool,
    /// Work the user interrupted before the server started it.
    pub cancelled: Option<Cancel>,
    /// Queue item the server took off the queue to start, until its `turn/started`.
    pub(crate) promoting: Option<String>,
    /// Highlighted prompt in queue mode, by message id, or `None` when closed.
    pub selected: Option<String>,
    /// Whether Enter loaded the highlighted prompt into the input for editing.
    pub editing: bool,
    /// Server-side hold for the prompt currently being edited.
    pub(crate) edit_hold: Option<edit_hold::EditHold>,
    /// A selected edit promoted while typing, plus its former FIFO position.
    consumed_edit: Option<ConsumedEdit>,
    /// Chat input saved when queue mode opened, restored when it exits.
    pub draft: String,
    /// The same draft with its mentions and mode, restored whole when present.
    pub draft_snapshot: Option<crate::edit_history::Snapshot>,
    /// Queue ids whose turn started before their enqueue answer landed.
    started: Vec<String>,
    /// Server ids of promoted queue items: a replace landing after promotion copies the edit instead.
    consumed: Vec<String>,
    /// Message ids removed while their enqueue was in flight: never restored, and removed once accepted; dropped when rejected.
    removed_unanswered: Vec<String>,
    /// Removed prompts the server accepted, until a queue update no longer lists them.
    removed_accepted: Vec<String>,
    /// Monotonic desired-state revision for server queue items.
    next_revision: u64,
}

/// Cap for late enqueue-answer ids and consumed server queue ids.
const QUEUE_ID_HISTORY: usize = 8;

impl QueueController {
    pub fn is_empty(&self) -> bool {
        self.items.is_empty()
    }

    pub fn len(&self) -> usize {
        self.items.len()
    }

    /// Whether the queue header offers the paused-queue shortcuts: queue mode rebinds Enter and Up.
    pub fn header_shortcuts(&self) -> bool {
        self.paused && self.selected.is_none()
    }

    pub fn position(&self, message_id: &str) -> Option<usize> {
        self.items
            .iter()
            .position(|item| item.message_id == message_id)
    }

    /// The highlighted prompt's position, or `None` once its turn has started.
    pub fn selected_position(&self) -> Option<usize> {
        self.position(self.selected.as_deref()?)
    }

    fn take_started(&mut self, queue_item_id: &str) -> bool {
        take_id(&mut self.started, queue_item_id)
    }

    fn remember_started(&mut self, queue_item_id: String) {
        remember_id(&mut self.started, queue_item_id);
    }

    /// Mark a server item promoted, so a replace that lands later copies the edit instead.
    pub(super) fn remember_consumed(&mut self, server_message_id: String) {
        remember_id(&mut self.consumed, server_message_id);
    }

    pub(super) fn is_consumed(&self, server_message_id: &str) -> bool {
        self.consumed.iter().any(|known| known == server_message_id)
    }

    /// Forget every queued prompt after a server-side session reset.
    pub fn clear(&mut self) {
        self.items.clear();
        self.started.clear();
        self.consumed.clear();
        self.removed_unanswered.clear();
        self.removed_accepted.clear();
        self.steering = None;
        self.steer_after_replace = None;
        self.deferred_prompt = None;
        self.selected = None;
        self.editing = false;
        self.edit_hold = None;
        self.consumed_edit = None;
        self.draft.clear();
        self.draft_snapshot = None;
        self.paused = false;
        self.cancelled = None;
        self.promoting = None;
    }
}

/// A turn started: a promotion it does not settle was a removal.
pub fn settle_promotion(app: &mut App, queue_item_id: Option<&str>) {
    if let Some(id) = app.queue.promoting.take() {
        if queue_item_id != Some(id.as_str()) {
            drop_group(app, &id);
        }
    }
}

/// Whether `queue_item_id` names a prompt this client queued: a turn naming another one ran outside the queue.
pub fn holds(app: &App, queue_item_id: &str) -> bool {
    app.queue.promoting.as_deref() == Some(queue_item_id)
        || (app.queue.items.iter()).any(|item| item.queue_item_id.as_deref() == Some(queue_item_id))
}

/// The promoted item ended without a `turn/started`, such as a turn that failed first: it settles like a start.
pub fn turn_completed(
    app: &mut App,
    client: &std::sync::Arc<crate::server::Client>,
    queue_item_id: Option<&str>,
) {
    let Some(id) = queue_item_id else {
        return;
    };
    if app.queue.promoting.as_deref() != Some(id) {
        return;
    }
    if matches!(&app.queue.cancelled, Some(Cancel::Prompt(cancelled)) if cancelled == id) {
        busy::give_up_cancel(app);
    }
    turn_started(app, client, id);
}

/// A queued prompt was promoted.
pub fn turn_started(
    app: &mut App,
    client: &std::sync::Arc<crate::server::Client>,
    queue_item_id: &str,
) -> bool {
    if app.queue.promoting.as_deref() == Some(queue_item_id) {
        app.queue.promoting = None;
    }
    let was_steering = steering::turn_started(app, queue_item_id);
    let was_blocking_hold = edit_hold::is_blocking(app);
    let Some(server_message_id) = app
        .queue
        .items
        .iter()
        .find(|item| item.queue_item_id.as_deref() == Some(queue_item_id))
        .map(|item| item.server_message_id.clone())
    else {
        app.queue.remember_started(queue_item_id.to_owned());
        return false;
    };
    app.queue.remember_consumed(server_message_id.clone());
    if app.queue.replacement_in_flight(&server_message_id) {
        events::retire_group(app, &server_message_id);
    } else {
        events::consume_group(app, client, &server_message_id, &[]);
    }
    if was_steering || (was_blocking_hold && !edit_hold::is_blocking(app)) {
        steering::flush_deferred(app, client);
    }
    true
}

fn take_id(ids: &mut Vec<String>, id: &str) -> bool {
    let Some(index) = ids.iter().position(|known| known == id) else {
        return false;
    };
    ids.remove(index);
    true
}

fn remember_id(ids: &mut Vec<String>, id: String) {
    if ids.iter().any(|known| known == &id) {
        return;
    }
    if ids.len() >= QUEUE_ID_HISTORY {
        ids.remove(0);
    }
    ids.push(id);
}

/// Drop one item and keep queue mode pointing at a prompt that still exists.
pub(crate) fn drop_item(app: &mut App, index: usize) -> QueueItem {
    let item = app.queue.items.remove(index);
    if !app
        .queue
        .items
        .iter()
        .any(|item| item.queue_item_id.is_none())
    {
        app.queue.started.clear();
    }
    if app.queue.selected.as_deref() == Some(item.message_id.as_str()) {
        if app.queue.editing {
            app.queue.consumed_edit = Some(ConsumedEdit::AwaitingConfirmation { position: index });
        } else {
            selection::reselect(app, index);
        }
    }
    item
}

/// Drop a server item that left the queue without running, with its rows.
pub(crate) fn drop_group(app: &mut App, queue_item_id: &str) {
    if matches!(&app.queue.cancelled, Some(Cancel::Prompt(id)) if id == queue_item_id) {
        busy::give_up_cancel(app);
    }
    while let Some(index) = app
        .queue
        .items
        .iter()
        .position(|item| item.queue_item_id.as_deref() == Some(queue_item_id))
    {
        let item = drop_item(app, index);
        app.view.transcript.remove(&item.message_id);
    }
}
