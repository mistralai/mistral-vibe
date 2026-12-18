//! The server's queue snapshots, authoritative over the local queue.

use std::sync::Arc;

use serde_json::Value;

use super::{Prompt, QueueItem};
use crate::app::App;
use crate::display_content;
use crate::server::{Client, ContentBlock, ImageAttachment, PublicTurnQueue, QueuedTurn};
use crate::transcript::local;

/// Replace the local queue and its rows with an adopted session's own, paused items included.
pub fn adopt(app: &mut App, queue: Option<&PublicTurnQueue>) {
    for item in &app.queue.items {
        app.view.transcript.remove(&item.message_id);
    }
    app.queue.clear();
    crate::commands::compact_queue::forget(app);
    if let Some(queue) = queue {
        app.queue.paused = queue.paused;
        for queued_turn in &queue.items {
            restore(app, queued_turn);
        }
    }
}

/// Apply a `turn/queueUpdated` queue.
pub fn sync(app: &mut App, client: &Arc<Client>, queue: &Value) {
    apply(app, client, &crate::utils::json::read(queue), None);
}

/// Make the server's queue the local one; a session snapshot names in `started` the queue items a turn ran.
pub(super) fn apply(
    app: &mut App,
    client: &Arc<Client>,
    queue: &PublicTurnQueue,
    snapshot: Option<&[&str]>,
) {
    app.queue.paused = queue.paused;
    if queue.paused {
        super::busy::give_up_prompt_cancel(app);
    }
    // A queue the server paused promotes nothing: a head leaving it was removed.
    let head = super::busy::promotion_candidate(app);
    let live: Vec<&str> = queue.items.iter().map(|item| item.id.as_str()).collect();
    // A start the runtime refused puts the item back; a snapshot is the whole picture, so it promotes nothing.
    if snapshot.is_some()
        || app
            .queue
            .promoting
            .as_deref()
            .is_some_and(|id| live.contains(&id))
    {
        app.queue.promoting = None;
    }
    let started = snapshot.unwrap_or_default();
    let departed: Vec<String> = app
        .queue
        .items
        .iter()
        .filter_map(|item| item.queue_item_id.clone())
        .filter(|id| !live.contains(&id.as_str()) && settled(app, id))
        .fold(Vec::new(), |mut ids, id| {
            if !ids.contains(&id) {
                ids.push(id);
            }
            ids
        });
    for id in departed {
        if started.contains(&id.as_str()) {
            super::turn_started(app, client, &id);
        } else if snapshot.is_none() && head.as_deref() == Some(id.as_str()) {
            // The server takes the head off the queue just before its `turn/started`.
            app.queue.promoting = Some(id);
        } else if app.queue.promoting.as_deref() != Some(id.as_str()) {
            super::drop_group(app, &id);
        }
    }
    for queued_turn in &queue.items {
        restore(app, queued_turn);
    }
    let listed: Vec<&str> = (queue.items.iter())
        .flat_map(|queued_turn| &queued_turn.entries)
        .filter_map(|entry| entry.entry_id.as_deref())
        .collect();
    app.queue.forget_unlisted_removals(&listed);
    super::busy::follow(app);
}

/// Whether the server's answer about `queue_item_id` is final: no request of ours still rewrites or steers it.
fn settled(app: &App, queue_item_id: &str) -> bool {
    app.queue.steering.as_deref() != Some(queue_item_id)
        && app
            .queue
            .items
            .iter()
            .filter(|item| item.queue_item_id.as_deref() == Some(queue_item_id))
            .all(|item| item.sent && !item.replacing)
}

fn restore(app: &mut App, queued_turn: &QueuedTurn) {
    let queue_item_id = queued_turn.id.as_str();
    if app
        .queue
        .items
        .iter()
        .any(|item| item.queue_item_id.as_deref() == Some(queue_item_id))
        || app.queue.started.iter().any(|id| id == queue_item_id)
    {
        return;
    }
    let mut entries = queued_turn.entries.iter().rev();
    let Some(entry) = entries.find(|entry| entry.role.as_deref() == Some("user")) else {
        return;
    };
    let Some(message_id) = entry.entry_id.as_deref() else {
        return;
    };
    // Removed before its enqueue answer: the answer removes it on the server.
    if app.queue.was_removed(message_id) {
        return;
    }
    let text = entry
        .content
        .iter()
        .filter_map(|block| match block {
            ContentBlock::Text { text } => Some(text.as_str()),
            _ => None,
        })
        .collect::<Vec<_>>()
        .join("\n\n");
    let images: Vec<_> = entry
        .content
        .iter()
        .filter_map(ImageAttachment::from_session_block)
        .collect();
    if let Some(index) = app.queue.position(message_id) {
        super::busy::rekey_cancel(app, message_id, queue_item_id);
        let item = &mut app.queue.items[index];
        item.queue_item_id = Some(queue_item_id.to_owned());
        item.prompt.images = images.clone();
        if item.sent {
            item.ever_sent = true;
            let text = &item.prompt.text;
            local::set_prompt(&mut app.view.transcript, message_id, text, &images);
        }
        return;
    }
    local::add_prompt(&mut app.view.transcript, message_id, &text, &images, true);
    let display = entry.annotations.get(display_content::ANNOTATION).cloned();
    let plugins = crate::plugin_mention::names(display.as_ref());
    if let Some(display) = display {
        app.view.transcript.patch_local(message_id, |entry| {
            entry["userDisplayContent"] = display;
        });
    }
    let revision = app.queue.revise_group(message_id);
    app.queue.items.push(QueueItem {
        queue_item_id: Some(queue_item_id.to_owned()),
        message_id: message_id.to_owned(),
        server_message_id: message_id.to_owned(),
        prompt: Prompt {
            text,
            images,
            plugins,
        },
        mentions: None,
        sent: true,
        ever_sent: true,
        revision,
        replacing: false,
        behind_compact: false,
    });
}
