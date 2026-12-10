//! Server-side edit holds preventing promotion while a queued prompt is edited.

use std::sync::Arc;

use crate::app::App;
use crate::server::{method, Client, TurnQueueEditParams};

use super::{replacement, steering, QueueEvent};

#[derive(Debug, Clone)]
pub(crate) struct EditHold {
    pub session_id: String,
    pub queue_item_id: String,
    pub edit_id: String,
    pub server_message_id: String,
    pub state: EditHoldState,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum EditHoldState {
    Starting,
    Active,
    CancelWhenStarted,
    SaveWhenStarted,
    Cancelling,
}

pub(crate) enum SaveAction {
    WaitForStart,
    SaveWithEdit(EditHold),
    ReplaceWithoutEdit,
}

pub(crate) fn is_blocking(app: &App) -> bool {
    app.queue.edit_hold.as_ref().is_some_and(|hold| {
        matches!(
            hold.state,
            EditHoldState::CancelWhenStarted
                | EditHoldState::SaveWhenStarted
                | EditHoldState::Cancelling
        )
    })
}

pub(crate) fn holds_group(app: &App, server_message_id: &str) -> bool {
    app.queue
        .edit_hold
        .as_ref()
        .is_some_and(|hold| hold.server_message_id == server_message_id)
}

pub(crate) fn start(app: &mut App, client: &Arc<Client>, server_message_id: &str) {
    if app.queue.edit_hold.is_some() {
        return;
    }
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let Some(queue_item_id) = app
        .queue
        .items
        .iter()
        .find(|item| item.server_message_id == server_message_id)
        .and_then(|item| item.queue_item_id.clone())
    else {
        return;
    };
    let edit_id = uuid::Uuid::new_v4().to_string();
    app.queue.edit_hold = Some(EditHold {
        session_id: session_id.clone(),
        queue_item_id: queue_item_id.clone(),
        edit_id: edit_id.clone(),
        server_message_id: server_message_id.to_owned(),
        state: EditHoldState::Starting,
    });
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let params = TurnQueueEditParams {
            session_id,
            queue_item_id,
            edit_id: edit_id.clone(),
        };
        let accepted = match serde_json::to_value(params) {
            Ok(value) => match client.request(method::TURN_QUEUE_EDIT_START, value).await {
                Ok(_) => true,
                Err(error) => {
                    tracing::warn!(%error, method = method::TURN_QUEUE_EDIT_START, "queue edit start failed");
                    false
                }
            },
            Err(_) => false,
        };
        QueueEvent::EditStarted { edit_id, accepted }
    });
}

pub(crate) fn start_if_editing(app: &mut App, client: &Arc<Client>, server_message_id: &str) {
    if !app.queue.editing || app.queue.edit_hold.is_some() {
        return;
    }
    let Some(position) = app.queue.selected_position() else {
        return;
    };
    if app.queue.items[position].server_message_id == server_message_id {
        start(app, client, server_message_id);
    }
}

pub(crate) fn cancel(app: &mut App, client: &Arc<Client>) {
    let Some(hold) = app.queue.edit_hold.as_mut() else {
        return;
    };
    match hold.state {
        EditHoldState::Starting | EditHoldState::SaveWhenStarted => {
            hold.state = EditHoldState::CancelWhenStarted;
        }
        EditHoldState::Active => {
            hold.state = EditHoldState::Cancelling;
            let hold = hold.clone();
            spawn_cancel(app, client, &hold);
        }
        EditHoldState::CancelWhenStarted | EditHoldState::Cancelling => {}
    }
}

pub fn abandon(app: &mut App, client: &Arc<Client>) {
    let Some(hold) = app.queue.edit_hold.take() else {
        return;
    };
    if hold.state == EditHoldState::Cancelling {
        return;
    }
    spawn_abandon(client, hold);
}

fn spawn_abandon(client: &Arc<Client>, hold: EditHold) {
    let client = client.clone();
    let params = TurnQueueEditParams {
        session_id: hold.session_id,
        queue_item_id: hold.queue_item_id,
        edit_id: hold.edit_id,
    };
    crate::work::spawn(async move {
        let _ = super::prompt::request(&client, method::TURN_QUEUE_EDIT_ABANDON, params).await;
    });
}

pub(crate) fn take_for_save(app: &mut App, server_message_id: &str) -> SaveAction {
    let Some(hold) = app.queue.edit_hold.as_mut() else {
        return SaveAction::ReplaceWithoutEdit;
    };
    if hold.server_message_id != server_message_id {
        return SaveAction::ReplaceWithoutEdit;
    }
    match hold.state {
        EditHoldState::Starting => {
            hold.state = EditHoldState::SaveWhenStarted;
            SaveAction::WaitForStart
        }
        EditHoldState::SaveWhenStarted => SaveAction::WaitForStart,
        EditHoldState::Active => {
            let hold = app.queue.edit_hold.take().unwrap();
            SaveAction::SaveWithEdit(hold)
        }
        EditHoldState::CancelWhenStarted | EditHoldState::Cancelling => {
            SaveAction::ReplaceWithoutEdit
        }
    }
}

pub(crate) fn started(app: &mut App, client: &Arc<Client>, edit_id: &str, accepted: bool) {
    let matches = app
        .queue
        .edit_hold
        .as_ref()
        .is_some_and(|hold| hold.edit_id == edit_id);
    if !matches {
        return;
    }
    if accepted {
        let state = app.queue.edit_hold.as_ref().unwrap().state;
        match state {
            EditHoldState::Starting => {
                app.queue.edit_hold.as_mut().unwrap().state = EditHoldState::Active;
            }
            EditHoldState::CancelWhenStarted => {
                let hold = app.queue.edit_hold.as_mut().unwrap();
                hold.state = EditHoldState::Cancelling;
                let hold = hold.clone();
                spawn_cancel(app, client, &hold);
            }
            EditHoldState::SaveWhenStarted => {
                let hold = app.queue.edit_hold.take().unwrap();
                let server_message_id = hold.server_message_id.clone();
                replacement::replace_group_with_edit(app, client, &server_message_id, Some(hold));
            }
            EditHoldState::Active | EditHoldState::Cancelling => {}
        }
        return;
    }
    let hold = app.queue.edit_hold.take().unwrap();
    match hold.state {
        EditHoldState::SaveWhenStarted => {
            replacement::replace_group_with_edit(app, client, &hold.server_message_id, None);
        }
        EditHoldState::CancelWhenStarted => {
            flush_unsent(app, client, &hold.server_message_id);
            steering::flush_deferred(app, client);
        }
        EditHoldState::Starting => {
            flush_unsent(app, client, &hold.server_message_id);
        }
        EditHoldState::Active | EditHoldState::Cancelling => {}
    }
}

pub(crate) fn cancelled(app: &mut App, client: &Arc<Client>, edit_id: &str) {
    let server_message_id = app
        .queue
        .edit_hold
        .as_ref()
        .filter(|hold| hold.edit_id == edit_id)
        .map(|hold| hold.server_message_id.clone());
    if let Some(server_message_id) = server_message_id {
        app.queue.edit_hold = None;
        flush_unsent(app, client, &server_message_id);
        steering::flush_deferred(app, client);
    }
}

pub(crate) fn cancel_detached(client: &Arc<Client>, hold: EditHold) {
    let client = client.clone();
    crate::work::spawn(async move {
        cancel_request(&client, hold.session_id, hold.queue_item_id, hold.edit_id).await;
    });
}

fn flush_unsent(app: &mut App, client: &Arc<Client>, server_message_id: &str) {
    if app
        .queue
        .items
        .iter()
        .any(|item| item.server_message_id == server_message_id && !item.sent)
    {
        replacement::replace_group(app, client, server_message_id);
    }
}

pub(crate) fn clear_for_group(app: &mut App, server_message_id: &str) {
    if holds_group(app, server_message_id) {
        app.queue.edit_hold = None;
    }
}

pub(crate) async fn cancel_request(
    client: &Arc<Client>,
    session_id: String,
    queue_item_id: String,
    edit_id: String,
) {
    let params = TurnQueueEditParams {
        session_id,
        queue_item_id,
        edit_id,
    };
    let _ = super::prompt::request(client, method::TURN_QUEUE_EDIT_CANCEL, params).await;
}

fn spawn_cancel(app: &App, client: &Arc<Client>, hold: &EditHold) {
    let (client, session_id, queue_item_id, edit_id) = (
        client.clone(),
        hold.session_id.clone(),
        hold.queue_item_id.clone(),
        hold.edit_id.clone(),
    );
    crate::ui_event::spawn(app, async move {
        cancel_request(&client, session_id, queue_item_id, edit_id.clone()).await;
        QueueEvent::EditCancelled { edit_id }
    });
}
