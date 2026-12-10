//! Serialized rewrites of the merged server queue item.

use std::sync::Arc;

use super::edit_hold::{self, EditHold};
use super::prompt::{entry, prepare};
use super::{merge_edit_images, steering, QueueEvent, ReplacementOutcome};
use crate::app::App;
use crate::commands::submission::new_message_id;
use crate::server::{
    method, Client, PreparedPrompt, RequestFailure, TurnQueueEditSaveParams, TurnQueueReplaceParams,
};

/// Fold all individually rendered busy-time prompts into one server queue item.
pub(super) fn replace_group(app: &mut App, client: &Arc<Client>, server_message_id: &str) {
    replace_group_with_edit(app, client, server_message_id, None);
}

pub(super) fn replace_group_with_edit(
    app: &mut App,
    client: &Arc<Client>,
    server_message_id: &str,
    edit_hold: Option<EditHold>,
) {
    let Some(session_id) = app.session.session_id.clone() else {
        if let Some(hold) = edit_hold {
            edit_hold::cancel_detached(client, hold);
            steering::flush_deferred(app, client);
        }
        return;
    };
    let Some(queue_item_id) = app
        .queue
        .items
        .iter()
        .find(|item| item.server_message_id == server_message_id)
        .and_then(|item| item.queue_item_id.clone())
    else {
        if let Some(hold) = edit_hold {
            edit_hold::cancel_detached(client, hold);
            steering::flush_deferred(app, client);
        }
        return;
    };
    let Some(revision) = app.queue.begin_replace(server_message_id) else {
        if let Some(hold) = edit_hold {
            edit_hold::cancel_detached(client, hold);
            steering::flush_deferred(app, client);
        }
        return;
    };
    let edit_id = edit_hold.map(|hold| hold.edit_id);
    let items = app
        .queue
        .items
        .iter()
        .filter(|item| item.server_message_id == server_message_id)
        .map(|item| {
            (
                item.message_id.clone(),
                item.prompt.text.clone(),
                app.chat_input
                    .pasted_images
                    .attach(&item.prompt.text, item.prompt.images.clone()),
                item.sent,
            )
        })
        .collect::<Vec<_>>();
    let members = app
        .queue
        .items
        .iter()
        .filter(|item| item.server_message_id == server_message_id)
        .map(|item| (item.message_id.clone(), item.ever_sent))
        .collect::<Vec<_>>();
    let mut plugins: Vec<Arc<str>> = Vec::new();
    for item in &app.queue.items {
        if item.server_message_id == server_message_id {
            for name in &item.prompt.plugins {
                if !plugins.contains(name) {
                    plugins.push(name.clone());
                }
            }
        }
    }
    let server_message_id = server_message_id.to_owned();
    let client = client.clone();
    let pastes = app.chat_input.collapsed_pastes.clone();
    crate::ui_event::spawn(app, async move {
        let prepared = async {
            let mut prompts = Vec::with_capacity(items.len());
            for (message_id, text, existing_images, sent) in items {
                let mut prompt = prepare(&client, &session_id, &text, &existing_images).await?;
                merge_edit_images(&mut prompt, &existing_images, &text);
                prompts.push((message_id, text, prompt, sent));
            }
            let text = prompts
                .iter()
                .map(|(_, fallback, prompt, _)| prompt.prompt_text.as_ref().unwrap_or(fallback))
                .cloned()
                .collect::<Vec<_>>()
                .join("\n\n");
            let mut merged = PreparedPrompt::from_text(text.clone());
            merged.images = prompts
                .iter()
                .flat_map(|(_, _, prompt, _)| prompt.images.iter().cloned())
                .collect();
            let covered = prompts
                .into_iter()
                .filter(|(_, _, _, sent)| !sent)
                .map(|(message_id, text, prompt, _)| {
                    (message_id, text, prompt.images, prompt.mentions)
                })
                .collect();
            Ok::<_, String>((text, merged, covered))
        }
        .await;
        let (covered, outcome) = match prepared {
            Ok((text, prepared, covered)) => {
                let entries = vec![entry(
                    server_message_id.clone(),
                    &prepared,
                    &text,
                    &pastes,
                    &plugins,
                )];
                let outcome = match edit_id {
                    Some(edit_id) => {
                        let params = TurnQueueEditSaveParams {
                            session_id: session_id.clone(),
                            queue_item_id: queue_item_id.clone(),
                            edit_id: edit_id.clone(),
                            idempotency_key: new_message_id(),
                            entries,
                        };
                        let outcome = save_edit_request(&client, params).await;
                        if matches!(outcome, ReplacementOutcome::Failed(_)) {
                            edit_hold::cancel_request(&client, session_id, queue_item_id, edit_id)
                                .await;
                        }
                        outcome
                    }
                    None => {
                        let params = TurnQueueReplaceParams {
                            idempotency_key: new_message_id(),
                            session_id,
                            queue_item_id,
                            entries,
                        };
                        replace_request(&client, params).await
                    }
                };
                (covered, outcome)
            }
            Err(error) => {
                tracing::warn!(%error, "queued prompt preparation failed");
                if let Some(edit_id) = edit_id {
                    edit_hold::cancel_request(&client, session_id, queue_item_id, edit_id).await;
                }
                (Vec::new(), ReplacementOutcome::Failed(Some(error)))
            }
        };
        let delivered = members
            .into_iter()
            .filter(|(_, ever_sent)| *ever_sent || matches!(outcome, ReplacementOutcome::Replaced))
            .map(|(message_id, _)| message_id)
            .collect();
        QueueEvent::GroupReplaced {
            server_message_id,
            revision,
            covered,
            delivered,
            outcome,
        }
    });
}

async fn replace_request(
    client: &Arc<Client>,
    params: TurnQueueReplaceParams,
) -> ReplacementOutcome {
    send_replace_like(client, method::TURN_QUEUE_REPLACE, params).await
}

async fn save_edit_request(
    client: &Arc<Client>,
    params: TurnQueueEditSaveParams,
) -> ReplacementOutcome {
    send_replace_like(client, method::TURN_QUEUE_EDIT_SAVE, params).await
}

async fn send_replace_like(
    client: &Arc<Client>,
    rpc_method: &'static str,
    params: impl serde::Serialize,
) -> ReplacementOutcome {
    let Ok(value) = serde_json::to_value(params) else {
        return ReplacementOutcome::Failed(None);
    };
    match client.request(rpc_method, value).await {
        Ok(_) => ReplacementOutcome::Replaced,
        Err(error)
            if error
                .downcast_ref::<RequestFailure>()
                .is_some_and(RequestFailure::is_not_found) =>
        {
            ReplacementOutcome::Consumed
        }
        Err(error) => {
            tracing::warn!(%error, method = rpc_method, "queue command failed");
            ReplacementOutcome::Failed(None)
        }
    }
}
