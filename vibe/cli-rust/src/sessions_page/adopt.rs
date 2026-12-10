//! Taking over a session the page opened or started: transcript, turn, queue and folder.

use std::sync::Arc;

use crate::app::App;
use crate::commands::submission;
use crate::server::{Client, PublicSessionState};
use crate::session_exit;
use crate::transcript::local;

/// Adopt `state` as the attached session, replacing the one the page was opened from;
/// `verb` names what happened ("Resumed", "Started").
pub fn adopt(app: &mut App, client: &Arc<Client>, state: &PublicSessionState, verb: &str) {
    drop_departed_callbacks(app, state);
    // The session left behind was on screen until now: nothing in it is unread.
    super::mark_current_seen(app, client);
    // The rows this client added to the session it leaves (its notices, its
    // own "Resumed" row) go with it; the adopted session mounts its own.
    app.view.transcript.clear();
    app.user_hints.on_session_reset();
    // The startup warnings belong to the session the page was opened on.
    crate::notices::close_startup(app);
    app.set_session_id(state.session.id.clone());
    if app.session.session_log_enabled
        && (verb == "Resumed"
            || state
                .history
                .as_ref()
                .is_some_and(|history| !history.is_empty()))
    {
        app.session.session_persisted = true;
    }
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
    let held = match std::mem::take(&mut app.session.held_for_picker) {
        true => crate::message_queue::take_held(app),
        false => Vec::new(),
    };
    crate::message_queue::abandon_edit_hold(app, client);
    crate::message_queue::adopt(app, state.turn_queue.as_ref());
    app.subagents.seed_snapshot(state.child_sessions.clone());
    crate::subagents::reset_views(app);
    crate::subagents::refresh(app);
    // Every history row is rebuilt fresh, so manual expansion resets to the fold flag.
    app.view.expanded.clear();
    app.todo_tracker.seed_from_history(state.history.as_ref());
    crate::goal::adopt(app, state.session.goal.clone(), true);
    crate::startup::banners::dismiss_whats_new(app);
    load_history(app, state);
    if let Some(cwd) = state.session.cwd.clone() {
        crate::cwd::follow(app, cwd);
    }
    // `/cd -` goes back to the folder this session left, never the one the previous session was in.
    app.session.previous_cwd = None;
    crate::worktree::adopt_state(app, state);
    crate::background_work::adopt_state(app, state);
    crate::loops::adopt_state(app, state);
    crate::event_handler::adopt_active_turn(app, state);
    let text = format!("{verb} session `{}`", short_id(&state.session.id));
    result(app, &text);
    crate::message_queue::flush_pending(app, client);
    crate::event_handler::process_initial_prompt(app, client);
    crate::message_queue::requeue(app, client, held);
}

/// Before adopting `state`, drop the callbacks of other sessions, held or late: resuming one delivers them again.
pub fn drop_departed_callbacks(app: &mut App, state: &PublicSessionState) {
    let adopted = |id: &str| {
        id == state.session.id || state.child_sessions.iter().any(|child| child.id == id)
    };
    let departing: Vec<String> = app
        .session
        .session_id
        .iter()
        .chain(app.subagents.sessions.iter().map(|child| &child.id))
        .filter(|id| !adopted(id))
        .cloned()
        .collect();
    app.session.departed_sessions.retain(|id| !adopted(id));
    for id in departing {
        remember_departed(app, id);
    }
    // On an older server no callback names its session, the adopted one's included: keep those.
    let other = |session: Option<&str>| session.is_some_and(|id| !adopted(id));
    let questions = crate::question_app::dismiss_sessions(app, other);
    let approvals = crate::approval::dismiss_sessions(app, other);
    if questions || approvals {
        relabel_waiting(app);
    }
}

/// Record a subagent a departed session announces after the switch, so the callbacks it sends next are dropped.
pub fn on_foreign_child(app: &mut App, params: &serde_json::Value) {
    let Some(child) = params["childSession"]["id"].as_str() else {
        return;
    };
    if app.departed_session(params["sessionId"].as_str()) {
        remember_departed(app, child.to_owned());
    }
}

fn remember_departed(app: &mut App, id: String) {
    if !app.session.departed_sessions.contains(&id) {
        app.session.departed_sessions.push(id);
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
