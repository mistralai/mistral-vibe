//! Client-to-server prompt-queue requests: enqueue, replace and remove.

use std::sync::Arc;

use serde_json::json;

use super::prompt::{entry, prepare, request};
use super::{drop_item, merge_edit_images, replacement, Prompt, QueueEvent, QueueItem};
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
    let merge_target = match held {
        true => app.queue.items.iter().find(|item| !item.ever_sent),
        false => app.queue.items.first(),
    }
    .filter(|item| {
        !app.queue.is_consumed(&item.server_message_id)
            || app.queue.replacement_in_flight(&item.server_message_id)
    })
    // Never join a prompt being started or that the user already interrupted.
    .filter(|_| app.queue.promoting.is_none() && app.queue.cancelled.is_none())
    .map(|item| (item.server_message_id.clone(), item.queue_item_id.clone()));
    let (server_message_id, queue_item_id) = merge_target
        .clone()
        .unwrap_or_else(|| (message_id.clone(), None));
    app.queue.items.push(QueueItem {
        queue_item_id,
        message_id: message_id.clone(),
        server_message_id: server_message_id.clone(),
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
    });
    app.queue.revise_group(&server_message_id);
    match merge_target {
        Some((_, Some(_))) => replacement::replace_group(app, client, &server_message_id),
        Some((_, None)) => {}
        None if held => {}
        None => send(app, client, message_id, text),
    }
}

/// Send prompts held until the session is ready or a queued `/compact` settled.
pub fn flush_pending(app: &mut App, client: &Arc<Client>) {
    let unsent: Vec<(String, String)> = app
        .queue
        .items
        .iter()
        .filter(|item| !item.ever_sent && item.message_id == item.server_message_id)
        .map(|item| (item.message_id.clone(), item.prompt.text.clone()))
        .collect();
    for (message_id, text) in unsent {
        send(app, client, message_id, text);
    }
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
pub fn append_held(app: &mut App, held: Vec<QueueItem>) {
    for item in &held {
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
    super::busy::follow(app);
    let (Some(session_id), Some(queue_item_id)) =
        (app.session.session_id.clone(), item.queue_item_id)
    else {
        return;
    };
    if app
        .queue
        .items
        .iter()
        .any(|remaining| remaining.server_message_id == item.server_message_id)
    {
        // The server echoes the merged entry under the group's id, so it must name a prompt still shown.
        let server_message_id = if item.message_id == item.server_message_id {
            app.queue.rekey_group(&item.server_message_id)
        } else {
            item.server_message_id
        };
        app.queue.revise_group(&server_message_id);
        replacement::replace_group(app, client, &server_message_id);
        return;
    }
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
