//! Client-to-server prompt-queue requests: enqueue, replace and remove.

use std::sync::Arc;

use serde_json::json;

use super::prompt::{entry, prepare, request};
use super::{drop_item, merge_edit_images, Prompt, QueueEvent, QueueItem};
use crate::app::{App, Status};
use crate::commands::submission::new_message_id;
use crate::display_content;
use crate::server::{method, Client, TurnEnqueueParams, TurnQueueRemoveParams};
use crate::transcript::local;

/// Mount a prompt as queued, then let the server decide when it becomes a turn.
pub fn enqueue_prompt(app: &mut App, client: &Arc<Client>, prompt: impl Into<Prompt>) {
    let Prompt {
        text,
        images,
        plugins,
    } = prompt.into();
    let images = app.chat_input.pasted_images.attach(&text, images);
    let message_id = new_message_id();
    // A queued `/compact` holds the prompt until its compaction ends.
    let held = crate::commands::compact_queue::holds_prompts(app);
    // Nothing runs or waits: the server starts it at once, so it shows as sent.
    let starts = app.queue.is_empty()
        && matches!(app.session.status, Status::Ready)
        && !crate::operation::compacting(app)
        && !crate::commands::gate::shell_in_flight(app);
    if images.is_empty() {
        match starts {
            true => local::add_message(&mut app.view.transcript, &message_id, "user", &text),
            false => local::add_pending_prompt(&mut app.view.transcript, &message_id, &text),
        }
    } else {
        local::add_prompt(
            &mut app.view.transcript,
            &message_id,
            &text,
            &images,
            !starts,
        );
    }
    if let Some(display) = display_content::build(&app.chat_input.collapsed_pastes, &text, &plugins)
    {
        app.view.transcript.patch_local(&message_id, |entry| {
            entry["userDisplayContent"] = display;
        });
    }
    app.queue.items.push(QueueItem {
        queue_item_id: None,
        message_id: message_id.clone(),
        server_message_id: message_id.clone(),
        prompt: Prompt {
            text: text.clone(),
            images,
            plugins,
        },
        mentions: None,
        // Unsent until the enqueue or replace containing this content lands.
        sent: false,
        ever_sent: false,
        revision: 0,
        replacing: false,
        behind_compact: held,
    });
    app.queue.revise_group(&message_id);
    if !held {
        flush_pending(app, client);
    }
}

/// Send the oldest unsent prompt once no enqueue awaits its answer: each send prepares the prompt before
/// enqueuing it, so a quick prompt sent alongside a slower one typed earlier would reach the server first.
pub fn flush_pending(app: &mut App, client: &Arc<Client>) {
    let in_flight = app
        .queue
        .items
        .iter()
        .any(|item| item.ever_sent && item.queue_item_id.is_none());
    if in_flight {
        return;
    }
    let Some(item) = app
        .queue
        .items
        .iter()
        .find(|item| !item.ever_sent && !crate::commands::compact_queue::is_held(app, item))
    else {
        return;
    };
    let (message_id, text) = (item.message_id.clone(), item.prompt.text.clone());
    send(app, client, message_id, text);
}

/// Take the prompts no session has seen yet, so a session switch can carry them over.
pub fn take_held(app: &mut App) -> Vec<QueueItem> {
    let (held, kept) = std::mem::take(&mut app.queue.items)
        .into_iter()
        .partition(|item| !item.ever_sent);
    app.queue.items = kept;
    held
}

/// Put prompts taken by `take_held` back behind the adopted queue, rows too: the server enqueues them there.
pub fn append_held(app: &mut App, mut held: Vec<QueueItem>) {
    for item in &mut held {
        // A barrier from the session left behind does not hold them on this one.
        item.behind_compact = false;
        if let Some(raw) = app.view.transcript.entry_raw(&item.message_id).cloned() {
            app.view.transcript.remove(&item.message_id);
            app.view.transcript.add(&json!({ "entry": raw }));
        }
    }
    app.queue.items.extend(held);
}

/// Enqueue prompts taken by `take_held` on the current session.
pub fn requeue(app: &mut App, client: &Arc<Client>, held: Vec<QueueItem>) {
    for item in held {
        enqueue_prompt(app, client, item.prompt);
    }
}

/// Release a queue the server paused.
pub fn resume(app: &mut App, client: &Arc<Client>) {
    if !app.queue.paused {
        return;
    }
    app.queue.paused = false;
    super::busy::give_up_prompt_cancel(app);
    super::busy::follow(app);
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let params = json!({"sessionId": session_id});
        let error = request(&client, method::TURN_QUEUE_RESUME, params)
            .await
            .err();
        QueueEvent::Resumed { session_id, error }
    });
}

/// Remove the highlighted prompt.
pub fn remove_selected(app: &mut App, client: &Arc<Client>) {
    if let Some(index) = app.queue.selected_position() {
        remove_at(app, client, index);
    }
}

/// Whether Ctrl+C removes a prompt shown as queued; the loading hint shares it.
pub fn has_removable(app: &App) -> bool {
    if app.queue.editing || app.queue.edit_hold.is_some() {
        return false;
    }
    crate::commands::compact_queue::is_queued(app)
        || app
            .queue
            .items
            .last()
            .is_some_and(|item| app.view.transcript.is_pending(&item.message_id))
}

/// Remove the newest queued prompt, the Ctrl+C step of the quit ladder.
pub fn pop_last(app: &mut App, client: &Arc<Client>) -> bool {
    if !has_removable(app) {
        return false;
    }
    if super::mutation_in_flight(app) || crate::commands::compact_queue::cancel_queued(app) {
        return true;
    }
    remove_at(app, client, app.queue.len() - 1);
    true
}

fn remove_at(app: &mut App, client: &Arc<Client>, index: usize) {
    let item = drop_item(app, index);
    app.view.transcript.remove(&item.message_id);
    match item.queue_item_id {
        Some(queue_item_id) => remove_request(app, client, queue_item_id),
        None if item.ever_sent => {
            app.queue.remember_removed(item.message_id);
            // The next prompt no longer waits for this one's answer.
            flush_pending(app, client);
        }
        None => {}
    }
    super::busy::follow(app);
}

/// Remove a server queue item the user dropped.
pub(super) fn remove_request(app: &App, client: &Arc<Client>, queue_item_id: String) {
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let client = client.clone();
    crate::work::spawn(async move {
        let params = TurnQueueRemoveParams {
            session_id,
            queue_item_id,
        };
        let _ = request(&client, method::TURN_QUEUE_REMOVE, params).await;
    });
}

/// Prepare the prompt then enqueue it.
fn send(app: &mut App, client: &Arc<Client>, message_id: String, text: String) {
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    if matches!(app.session.status, Status::Starting | Status::Failed) {
        return;
    }
    app.session.incomplete_stream_retries = 0;
    let (existing_images, plugins) = if let Some(index) = app.queue.position(&message_id) {
        app.queue.items[index].mark_sent();
        let prompt = &app.queue.items[index].prompt;
        (prompt.images.clone(), prompt.plugins.clone())
    } else {
        (Vec::new(), Vec::new())
    };
    super::busy::follow(app);
    let client = client.clone();
    let pastes = app.chat_input.collapsed_pastes.clone();
    crate::ui_event::spawn(app, async move {
        match prepare(&client, &session_id, &text, &existing_images).await {
            Ok(mut prepared) => {
                merge_edit_images(&mut prepared, &existing_images, &text);
                let images = prepared.images.clone();
                let mentions = prepared.mentions.clone();
                let params = TurnEnqueueParams {
                    idempotency_key: message_id.clone(),
                    session_id: session_id.clone(),
                    entries: vec![entry(
                        message_id.clone(),
                        &prepared,
                        &text,
                        &pastes,
                        &plugins,
                    )],
                };
                match serde_json::to_value(params) {
                    Ok(value) => match client.request(method::TURN_ENQUEUE, value).await {
                        Ok(accepted) => match accepted
                            .get("queueItemId")
                            .and_then(|value| value.as_str())
                            .map(str::to_owned)
                        {
                            Some(queue_item_id) => QueueEvent::Accepted {
                                message_id,
                                queue_item_id,
                                session_id,
                                images,
                                mentions,
                            },
                            None => QueueEvent::Rejected {
                                message_id,
                                error: None,
                            },
                        },
                        Err(error) => QueueEvent::Rejected {
                            message_id,
                            error: Some(format!("{error:#}")),
                        },
                    },
                    Err(error) => QueueEvent::Rejected {
                        message_id,
                        error: Some(error.to_string()),
                    },
                }
            }
            Err(error) => QueueEvent::Rejected {
                message_id,
                error: Some(error),
            },
        }
    });
}
