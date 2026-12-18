//! Taking over a session the page opened or started: transcript, turn, queue and folder.

use std::sync::Arc;

use crate::app::App;
use crate::commands::submission;
use crate::server::{Client, PublicSessionState};
use crate::session_exit;
use crate::session_state::{self, Adopt};
use crate::transcript::local;

/// Adopt `state` as the attached session, replacing the one the page was opened from;
/// `verb` names what happened ("Resumed", "Started").
pub fn adopt(app: &mut App, client: &Arc<Client>, state: &PublicSessionState, verb: &str) {
    // The session left behind was on screen until now: nothing in it is unread.
    super::mark_current_seen(app, client);
    // The rows this client added to the session it leaves (its notices, its
    // own "Resumed" row) go with it; the adopted session mounts its own.
    app.view.transcript.clear();
    app.user_hints.clear_working();
    // The startup warnings belong to the session the page was opened on.
    crate::notices::close_startup(app);
    crate::startup::banners::dismiss_whats_new(app);
    app.terminal_notifier
        .set_default_title(state.session.title.as_deref().unwrap_or(""));
    app.set_active_turn(None);
    crate::thinking_picker::turn_ended(app);
    // The exit delta restarts from the adopted session's accumulated usage.
    app.session.usage_baseline = Some(
        state
            .session
            .token_usage
            .unwrap_or_else(|| session_exit::current_usage(app)),
    );
    // Retire the previous session's open turn data and drop any summary still in flight.
    crate::turn_summary::on_turn_end(app, client);
    crate::turn_summary::cancel(app);
    // The operation the previous session ran no longer gates this one, and its reply is dropped.
    app.operation = None;
    // Commands typed for the session left behind never run on this one; the startup page's wait for it.
    if !app.session.held_for_picker {
        app.waiting.clear();
    }
    if app.clearing.take().is_some() {
        app.view.command_loading = false;
    }
    let held = match std::mem::take(&mut app.session.held_for_picker) {
        true => crate::message_queue::take_held(app),
        false => Vec::new(),
    };
    session_state::adopt_following_cwd(app, client, state, Adopt::Replace);
    if app.session.session_log_enabled && verb == "Resumed" {
        app.session.session_persisted = true;
    }
    // `/cd -` goes back to the folder this session left, never the one the previous session was in.
    app.session.previous_cwd = None;
    crate::event_handler::adopt_active_turn(app, state);
    let text = format!("{verb} session `{}`", short_id(&state.session.id));
    result(app, &text);
    crate::message_queue::flush_pending(app, client);
    crate::event_handler::process_initial_prompt(app, client);
    crate::message_queue::requeue(app, client, held);
}

/// Before adopting `state`, drop the callbacks of the sessions left, held or late: resuming one delivers them again.
pub fn drop_departed_callbacks(app: &mut App, state: &PublicSessionState) {
    let opened = state.session.id.as_str();
    let listed = |id: &str| id == opened || state.child_sessions.iter().any(|child| child.id == id);
    let current = app.session.session_id.clone();
    // A rewind rewrites the same session: only its subagents the state no longer lists leave.
    let switching = current.as_deref() != Some(opened);
    if let Some(main) = current {
        let children = app.subagents.sessions.iter().map(|child| child.id.clone());
        let leaving: Vec<String> = std::iter::once(main.clone()).chain(children).collect();
        for id in leaving.into_iter().filter(|id| !listed(id)) {
            remember_departed(app, id, main.clone());
        }
    }
    // Resuming a session takes back its subagents too, those the adopted state predates included.
    app.session
        .departed_sessions
        .retain(|(id, main)| !(switching && main == opened) && !listed(id));
    let departed = app.session.departed_sessions.clone();
    let left = |session: Option<&str>| {
        session.is_some_and(|id| departed.iter().any(|(gone, _)| gone == id))
    };
    let questions = crate::question_app::dismiss_sessions(app, left);
    let approvals = crate::approval::dismiss_sessions(app, left);
    if questions || approvals {
        relabel_waiting(app);
    }
}

/// Record a subagent a departed session announces after the switch, so the callbacks it sends next are dropped.
pub fn on_foreign_child(app: &mut App, params: &serde_json::Value) {
    let Some(child) = params["childSession"]["id"].as_str() else {
        return;
    };
    let parent = params["sessionId"].as_str();
    let main = app
        .session
        .departed_sessions
        .iter()
        .find(|(id, _)| Some(id.as_str()) == parent)
        .map(|(_, main)| main.clone());
    if let Some(main) = main {
        remember_departed(app, child.to_owned(), main);
    }
}

fn remember_departed(app: &mut App, id: String, main: String) {
    if !app
        .session
        .departed_sessions
        .iter()
        .any(|(gone, _)| *gone == id)
    {
        app.session.departed_sessions.push((id, main));
    }
}

/// The waiting label may name a dropped callback: show the label of one still waiting.
fn relabel_waiting(app: &mut App) {
    let label = match crate::approval::waiting(app) {
        Some(callback) => Some(crate::approval::waiting_label(callback).to_owned()),
        None => crate::question_app::question_callback_active(app)
            .then(|| app.question_app.title.clone())
            .flatten(),
    };
    if let Some(label) = label {
        app.view.loading.begin_action_required(&label);
    }
}

/// A status row under the adopted transcript.
pub fn result(app: &mut App, text: &str) {
    let id = submission::new_message_id();
    local::add_command_status(&mut app.view.transcript, &id, text);
}

fn scroll_to_bottom(app: &mut App) {
    app.view.to_bottom();
    app.view.last_total = 0;
    app.view.scroll_to_entry = None;
    crate::selection::cancel_drag(app);
    app.selection.region = None;
}

/// Load `state`'s history, keeping this client's own rows around it.
pub fn load_history(app: &mut App, state: &PublicSessionState) {
    scroll_to_bottom(app);
    crate::transcript_search::reset(app);
    app.view.transcript.load_snapshot(state);
    app.view
        .transcript_cache
        .start_history(app.view.transcript.entry_count());
    app.expand_rebuilt_tools();
}

/// The last 8 characters of a session id: random in a UUIDv7, unlike its time-ordered start.
pub fn short_id(id: &str) -> &str {
    id.get(id.len().saturating_sub(8)..).unwrap_or(id)
}
