//! Subagent stops, from the subagents window or a child view: `s` the highlighted subagent, `a` every running or waiting one, Ctrl+C in a child view the viewed one.

use std::sync::Arc;

use serde_json::json;

use super::list::session_id_at;
use super::Severity;
use crate::app::App;
use crate::commands::CommandEvent;
use crate::hints::{self, action, Hint};
use crate::server::request_error::describe;
use crate::server::{
    method, Client, PublicChildSession, SubagentsInterruptResponse, TurnInterruptParams,
};
use crate::transcript::local;
use crate::utils::text::bounded_row;

/// The turn's reason the subagent's result shows, as Vibe Desktop sends it.
const REASON: &str = "Stopped by user";

/// The subagents a stop would reach: running or waiting, and not already asked to stop.
fn stoppable_count(app: &App) -> usize {
    let subagents = &app.subagents;
    let sessions = &subagents.sessions;
    sessions
        .iter()
        .filter(|child| subagents.stoppable(child))
        .count()
}

/// Whether subagent `id` runs or waits on a turn not yet asked to stop.
fn stoppable_id(app: &App, id: &str) -> bool {
    let subagents = &app.subagents;
    let mut sessions = subagents.sessions.iter();
    sessions.any(|child| child.id == id && subagents.stoppable(child))
}

/// `s stop` while the marked row can be stopped, `a stop all` while any subagent can: `a` spares moving to it.
pub fn hints(app: &App) -> Vec<Hint> {
    let marked = target(app).is_some_and(|id| stoppable_id(app, &id));
    let any = stoppable_count(app) > 0;
    [
        (marked, ("s", action::STOP)),
        (any, ("a", action::STOP_ALL)),
    ]
    .into_iter()
    .filter_map(|(shown, hint)| shown.then_some(hint))
    .collect()
}

/// The child view's footer: the window's stop keys, then `Esc back`.
pub fn view_hints(app: &App) -> Vec<Hint> {
    [hints(app), vec![hints::BACK]].concat()
}

/// Whether Ctrl+C in a child view interrupts the viewed subagent: it runs or waits on a turn not yet asked to stop.
pub fn viewed_stoppable(app: &App) -> bool {
    let viewed = app.subagents.viewed_subagent_id.as_deref();
    viewed.is_some_and(|id| stoppable_id(app, id))
}

/// Ctrl+C in a child view: interrupt the viewed subagent's turn, as `s` on its row does.
pub fn interrupt_viewed(app: &mut App, client: &Arc<Client>) {
    if let Some(id) = app.subagents.viewed_subagent_id.clone() {
        stop(app, client, &id);
    }
}

/// `s` stops the marked subagent and `a` all of them; other letters do nothing.
pub fn key(app: &mut App, client: &Arc<Client>, letter: char) {
    match letter {
        's' => {
            if let Some(id) = target(app) {
                stop(app, client, &id);
            }
        }
        'a' => stop_all(app, client),
        _ => {}
    }
}

/// A stop the server refused: its turns can be stopped again, and `message` shows in the open child view, else on Main as row `id`.
pub fn failed(app: &mut App, turns: &[(String, String)], id: &str, message: &str) {
    for turn in turns {
        app.subagents.stop_requested.remove(turn);
    }
    let Some(viewed) = app.subagents.viewed_subagent_id.clone() else {
        local::add_command_error(&mut app.view.transcript, id, message);
        return;
    };
    let message = bounded_row(message);
    let transcripts = &mut app.subagents.transcripts;
    transcripts.append_local_user_message(&viewed, &message, Severity::Error);
    super::anchor(app);
}

/// The row the bar marks: the hovered row, else the highlighted one.
fn target(app: &App) -> Option<String> {
    let list = &app.subagents.list;
    let marked = list.mouse_session_id.clone();
    marked.or_else(|| session_id_at(app, list.options.selected()))
}

/// Remember `turns` as asked to stop, dropping turns no child still runs.
fn request(app: &mut App, turns: &[(String, String)]) {
    let subagents = &mut app.subagents;
    let sessions = &subagents.sessions;
    subagents.stop_requested.retain(|(id, turn)| {
        let running = |child: &&PublicChildSession| child.active_turn_id.as_ref() == Some(turn);
        sessions.iter().filter(running).any(|child| &child.id == id)
    });
    subagents.stop_requested.extend(turns.iter().cloned());
}

/// Interrupt subagent `id`'s turn once; Main, settled subagents and a turn already asked to stop do nothing.
fn stop(app: &mut App, client: &Arc<Client>, id: &str) {
    let subagents = &app.subagents;
    let Some(child) = subagents.sessions.iter().find(|child| child.id == id) else {
        return;
    };
    let (true, Some(turn_id)) = (subagents.stoppable(child), child.active_turn_id.clone()) else {
        return;
    };
    let name = child.name.clone();
    let turns = vec![(id.to_owned(), turn_id.clone())];
    request(app, &turns);
    let params = TurnInterruptParams {
        session_id: id.to_owned(),
        expected_turn_id: turn_id,
    };
    let (client, tx) = (client.clone(), app.command_tx.clone());
    crate::work::spawn(async move {
        let value = serde_json::to_value(params).unwrap_or_default();
        let Err(error) = client.request(method::TURN_INTERRUPT, value).await else {
            return;
        };
        let message = format!("Failed to stop {name}: {}", describe(&error));
        let event = CommandEvent::SubagentStopFailed { turns, message };
        crate::input::deliver(tx, event).await;
    });
}

/// Stop every running or waiting subagent; each one that fails to stop says why and can be stopped again.
fn stop_all(app: &mut App, client: &Arc<Client>) {
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let subagents = &app.subagents;
    let turns: Vec<(String, String)> = subagents
        .sessions
        .iter()
        .filter(|child| subagents.stoppable(child))
        .filter_map(|child| Some((child.id.clone(), child.active_turn_id.clone()?)))
        .collect();
    if turns.is_empty() {
        return;
    }
    request(app, &turns);
    let (client, tx) = (client.clone(), app.command_tx.clone());
    crate::work::spawn(async move {
        let params = json!({ "sessionId": session_id, "reason": REASON });
        let turn_of = |id: &str| {
            turns
                .iter()
                .filter(|(child, _)| child == id)
                .cloned()
                .collect()
        };
        let failures: Vec<(Vec<(String, String)>, String)> = match client
            .request(method::SESSION_SUBAGENTS_INTERRUPT, params)
            .await
        {
            Ok(value) => serde_json::from_value::<SubagentsInterruptResponse>(value)
                .unwrap_or_default()
                .results
                .into_iter()
                .filter(|result| result.outcome == "failed")
                .map(|result| {
                    let message = format!(
                        "Failed to stop {}: {}",
                        result.name,
                        result.error.unwrap_or_default()
                    );
                    (turn_of(&result.session_id), message)
                })
                .collect(),
            Err(error) => {
                let message = format!("Failed to stop subagents: {}", describe(&error));
                vec![(turns.clone(), message)]
            }
        };
        for (turns, message) in failures {
            let event = CommandEvent::SubagentStopFailed { turns, message };
            crate::input::deliver(tx.clone(), event).await;
        }
    });
}
