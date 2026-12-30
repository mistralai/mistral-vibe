//! Atomic transfer of an accepted queue item into the active turn.

use std::sync::Arc;

use super::{DeferredPrompt, Prompt, QueueEvent};
use crate::app::{App, Status};
use crate::server::{is_steer, method, Client, RequestFailure, TurnQueueSteerParams};

pub fn is_active(app: &App) -> bool {
    app.queue.steering.is_some()
}

pub fn mutation_in_flight(app: &App) -> bool {
    app.queue.any_replacement_in_flight() || is_active(app) || super::edit_hold::is_blocking(app)
}

pub fn defer_prompt(app: &mut App, prompt: Prompt) -> bool {
    if app.queue.deferred_prompt.is_some() {
        return false;
    }
    let releases = app.queue.paused;
    app.queue.deferred_prompt = Some(DeferredPrompt { prompt, releases });
    true
}

/// Whether an empty Enter would steer the accepted queue into the running turn.
pub fn can_steer(app: &App) -> bool {
    !app.queue.paused
        && app.queue.selected.is_none()
        && app.queue.steering.is_none()
        && !super::edit_hold::is_blocking(app)
        && matches!(app.session.status, Status::Generating { .. })
        && app.session.active_turn_id.is_some()
        && app
            .queue
            .items
            .first()
            .is_some_and(|item| item.queue_item_id.is_some())
}

/// Send the oldest queued prompt into the active turn without rebuilding it.
pub fn steer_pending(app: &mut App, client: &Arc<Client>) -> bool {
    if !can_steer(app) {
        return false;
    }
    let (Some(session_id), Some(expected_turn_id), Some(item)) = (
        app.session.session_id.clone(),
        app.session.active_turn_id.clone(),
        app.queue.items.first(),
    ) else {
        return false;
    };
    let Some(queue_item_id) = item.queue_item_id.clone() else {
        return false;
    };
    let server_message_id = item.server_message_id.clone();
    let unsent = !item.sent && !crate::commands::compact_queue::is_held(app, item);
    if app.queue.replacement_in_flight(&server_message_id) || unsent {
        app.queue.steer_after_replace = Some((server_message_id.clone(), expected_turn_id));
        if !app.queue.replacement_in_flight(&server_message_id) {
            super::replacement::replace_group(app, client, &server_message_id);
        }
        return true;
    }
    app.queue.steering = Some(queue_item_id.clone());
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let params = TurnQueueSteerParams {
            session_id,
            queue_item_id: queue_item_id.clone(),
            expected_turn_id: expected_turn_id.clone(),
        };
        let accepted = match serde_json::to_value(params) {
            Ok(value) => match client.request(method::TURN_QUEUE_STEER, value).await {
                Ok(result)
                    if result["queueItemId"] == queue_item_id.as_str()
                        && result["turnId"] == expected_turn_id.as_str() =>
                {
                    Some(true)
                }
                Ok(_) => None,
                // The server answered with an error: the item stayed queued.
                Err(error) if matches!(error.downcast_ref(), Some(RequestFailure::Rpc(_))) => {
                    Some(false)
                }
                Err(_) => None,
            },
            Err(_) => Some(false),
        };
        QueueEvent::SteerSettled {
            queue_item_id,
            accepted,
        }
    });
    true
}

/// Forget a steer that waited for `server_message_id`'s replace.
pub(super) fn drop_deferred_steer(app: &mut App, server_message_id: &str) {
    if let Some((id, _)) = &app.queue.steer_after_replace {
        if id == server_message_id {
            app.queue.steer_after_replace = None;
        }
    }
}

/// Run a waiting steer once its own prompt's replace settled, if that prompt is still the head of the same turn.
pub(super) fn steer_deferred(app: &mut App, client: &Arc<Client>) {
    let Some((id, turn)) = app.queue.steer_after_replace.clone() else {
        return;
    };
    if app.queue.replacement_in_flight(&id) {
        return;
    }
    app.queue.steer_after_replace = None;
    let head = app
        .queue
        .items
        .first()
        .map(|item| item.server_message_id.as_str());
    if head == Some(id.as_str()) && app.session.active_turn_id.as_deref() == Some(turn.as_str()) {
        steer_pending(app, client);
    }
}

pub(crate) fn settled(
    app: &mut App,
    client: &Arc<Client>,
    queue_item_id: &str,
    accepted: Option<bool>,
) {
    if app.queue.steering.as_deref() != Some(queue_item_id) || accepted != Some(false) {
        return;
    }
    app.queue.steering = None;
    tracing::warn!(queue_item_id, "queued steer rejected");
    flush_deferred(app, client);
}

/// Finalize the queued widgets only when their accepted steer enters history.
pub fn history_added(app: &mut App, client: &Arc<Client>, params: &serde_json::Value) -> bool {
    let entry = &params["entry"];
    if entry["type"] != "message" || entry["role"] != "user" || !is_steer(entry) {
        return false;
    }
    let Some(entry_id) = entry["id"].as_str() else {
        return false;
    };
    let Some(item) = app
        .queue
        .items
        .iter()
        .find(|item| item.server_message_id == entry_id)
    else {
        return false;
    };
    let server_message_id = item.server_message_id.clone();
    let is_our_steer = app
        .queue
        .steering
        .as_deref()
        .is_some_and(|steering| item.queue_item_id.as_deref() == Some(steering));
    if is_our_steer {
        finish(app, client, &server_message_id);
    } else {
        settle_external_steer(app, client, &server_message_id);
    }
    true
}

/// Settle a queued prompt steered by the server (e.g. into a waiting turn) or another client.
fn settle_external_steer(app: &mut App, client: &Arc<Client>, server_message_id: &str) {
    if app.queue.replacement_in_flight(server_message_id) {
        app.queue.remember_consumed(server_message_id.to_owned());
        super::events::retire_group(app, server_message_id);
    } else {
        super::events::consume_group(app, client, server_message_id, &[]);
    }
}

/// Settle an uncertain steer from a session snapshot, then take its queue as the local one.
pub fn reconcile_snapshot(
    app: &mut App,
    client: &Arc<Client>,
    state: &crate::server::PublicSessionState,
) {
    let started: Vec<&str> = (state.turns.iter().flatten())
        .filter_map(|turn| turn["queueItemId"].as_str())
        .collect();
    if let Some(queue_item_id) = app.queue.steering.clone() {
        settle_steer(app, client, state, &queue_item_id, &started);
    }
    let steered: Vec<&str> = (state.history.iter().flatten())
        .filter(|entry| entry["role"] == "user" && is_steer(entry))
        .filter_map(|entry| entry["id"].as_str())
        .collect();
    let steered_ids: Vec<String> = app
        .queue
        .items
        .iter()
        .filter(|item| steered.contains(&item.server_message_id.as_str()))
        .map(|item| item.server_message_id.clone())
        .fold(Vec::new(), |mut ids, id| {
            if !ids.contains(&id) {
                ids.push(id);
            }
            ids
        });
    for server_message_id in steered_ids {
        settle_external_steer(app, client, &server_message_id);
    }
    if let Some(queue) = &state.turn_queue {
        super::snapshot::apply(app, client, queue, Some(&started));
    }
}

fn settle_steer(
    app: &mut App,
    client: &Arc<Client>,
    state: &crate::server::PublicSessionState,
    queue_item_id: &str,
    started: &[&str],
) {
    let server_message_id = app
        .queue
        .items
        .first()
        .map(|item| item.server_message_id.clone());
    let steered = server_message_id.as_deref().is_some_and(|message_id| {
        state.history.as_ref().is_some_and(|history| {
            history.iter().any(|entry| {
                entry["id"] == message_id && entry["role"] == "user" && is_steer(entry)
            })
        })
    });
    let still_queued = state
        .turn_queue
        .as_ref()
        .is_some_and(|queue| queue.items.iter().any(|item| item.id == queue_item_id));
    if steered {
        if let Some(server_message_id) = server_message_id {
            finish(app, client, &server_message_id);
        }
    } else if still_queued {
        app.queue.steering = None;
        flush_deferred(app, client);
    } else if started.contains(&queue_item_id) {
        super::turn_started(app, client, queue_item_id);
    } else {
        discard(app, client, server_message_id.as_deref());
    }
}

fn finish(app: &mut App, client: &Arc<Client>, server_message_id: &str) {
    app.queue.steering = None;
    super::events::retire_group(app, server_message_id);
    flush_deferred(app, client);
}

fn discard(app: &mut App, client: &Arc<Client>, server_message_id: Option<&str>) {
    app.queue.steering = None;
    while let Some(index) = server_message_id.and_then(|message_id| {
        app.queue
            .items
            .iter()
            .position(|item| item.server_message_id == message_id)
    }) {
        let item = super::drop_item(app, index);
        app.view.transcript.remove(&item.message_id);
    }
    flush_deferred(app, client);
}

pub(crate) fn turn_started(app: &mut App, queue_item_id: &str) -> bool {
    if app.queue.steering.as_deref() != Some(queue_item_id) {
        return false;
    }
    app.queue.steering = None;
    true
}

/// Send the prompt typed during a mutation; typed on a held queue, it releases it like a direct prompt.
pub(crate) fn flush_deferred(app: &mut App, client: &Arc<Client>) {
    if let Some(DeferredPrompt { prompt, releases }) = app.queue.deferred_prompt.take() {
        super::requests::enqueue_prompt(app, client, prompt);
        if releases {
            super::requests::resume(app, client);
        }
    }
}
