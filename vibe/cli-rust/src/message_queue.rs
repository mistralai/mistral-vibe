//! The app-server prompt queue: accepted prompts, their edits and removals.

mod edit;
mod edit_hold;
mod events;
mod images;
mod interrupt;
mod prompt;
mod replacement;
mod requests;
mod selection;
mod snapshot;
mod state;
mod steering;

pub use edit::{replace_selected, save_edit};
pub use edit_hold::abandon as abandon_edit_hold;
pub use events::{apply_event, QueueEvent, ReplacementOutcome};
pub use images::merge_edit_images;
pub use interrupt::{interrupt_on_start, interrupt_pending, take_interrupt_on_start};
pub use prompt::Prompt;
pub use requests::{
    enqueue_prompt, flush_pending, has_removable, pop_last, remove_selected, requeue, resume,
    take_held,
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
use crate::clock::UiInstant;

/// A `/compact` typed while busy, which holds the prompts typed after it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CompactBarrier {
    /// Waits for the turn and the prompts queued before it; holds the typed command.
    Queued(String),
    /// Its compaction started and has not answered yet.
    Running,
}

/// A prompt the server accepted and has not promoted to a turn yet.
pub struct QueueItem {
    /// Server queue id, `None` until the enqueue answer lands.
    pub queue_item_id: Option<String>,
    /// Transcript entry id of the queued message; the UI's stable identity for
    /// this prompt.
    pub message_id: String,
    /// User-entry id owned by the single merged server queue item. Later
    /// busy-time prompts keep their own UI id but share this server id.
    pub server_message_id: String,
    /// Its text, images and plugins, marked on every send.
    pub prompt: Prompt,
    /// Mention stats of the sent revision, reported once the prompt runs.
    pub mentions: Option<serde_json::Value>,
    /// Whether this prompt's current content is part of the server queue item.
    pub sent: bool,
    /// Whether any revision was sent or is being sent under this message id.
    pub ever_sent: bool,
    /// Desired group revision containing this prompt.
    pub revision: u64,
    /// Whether one replace request for this group is in flight.
    pub replacing: bool,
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
    /// Retry the requested steer after the latest queue contents are accepted.
    pub(crate) steer_after_replace: bool,
    /// One prompt submitted while a queue mutation is in flight, and whether the queue was held then.
    pub(crate) deferred_prompt: Option<DeferredPrompt>,
    /// Whether the server holds the queue until the user resumes it.
    pub paused: bool,
    /// A `/compact` typed while busy, until its compaction ends; later prompts wait for it.
    pub compact: Option<CompactBarrier>,
    /// When the user interrupted a turn the server had not started yet.
    pub interrupt_on_start: Option<UiInstant>,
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
    /// Server ids of consumed queue items: new prompts never merge into them.
    consumed: Vec<String>,
    /// Monotonic desired-state revision for merged queue items.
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

    pub(crate) fn promotion_pending(&self, queue_item_id: &str) -> bool {
        (self.started.iter().any(|id| id == queue_item_id)
            && self.items.iter().any(|item| item.queue_item_id.is_none()))
            || self.items.iter().any(|item| {
                item.queue_item_id.as_deref() == Some(queue_item_id)
                    && self.is_consumed(&item.server_message_id)
            })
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

    /// Mark the whole server item consumed so later prompts cannot merge into it.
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
        self.steering = None;
        self.steer_after_replace = false;
        self.deferred_prompt = None;
        self.selected = None;
        self.editing = false;
        self.edit_hold = None;
        self.consumed_edit = None;
        self.draft.clear();
        self.draft_snapshot = None;
        self.paused = false;
        self.compact = None;
        self.interrupt_on_start = None;
    }
}

/// A queued prompt was promoted.
pub fn turn_started(
    app: &mut App,
    client: &std::sync::Arc<crate::server::Client>,
    queue_item_id: &str,
) -> bool {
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
