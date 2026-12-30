//! Adopt a `PublicSessionState`: the one path every snapshot, read, switch and handoff takes.

use std::sync::Arc;

use crate::app::{App, Status};
use crate::server::{Client, PublicSessionState};
use crate::{approval, message_queue, question_app, sessions_page, subagents, ui};

/// How a state lands on what the client already shows.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Adopt {
    /// ADR 0009: a live same-session snapshot keeps the loaded contiguous prefix and merges its page.
    Live,
    /// A `connection/resync` read of the same session replaces the history; an open child view
    /// stays and reads its child again (child views read their history, they do not follow events),
    /// and the goal is not attached again.
    Resync,
    /// Another session replaces the shown one (startup, the Sessions page, `/clear`); the
    /// previous session's queue, callbacks and child views go.
    Replace,
    /// A rewind or summary rewrote the session: as `Replace`, but child views stay, the goal is
    /// not attached again and the caller settles the todo list.
    Rewind,
    /// A compaction or a cleared context moved on to a new session: rows, queue, todos and goal
    /// stay, and the server moves the open callbacks over.
    Handoff,
}

/// Apply `state` to the transcript, queue, callbacks and every per-session tracker.
pub fn adopt(app: &mut App, client: &Arc<Client>, state: &PublicSessionState, mode: Adopt) {
    if matches!(mode, Adopt::Replace | Adopt::Rewind) {
        message_queue::abandon_edit_hold(app, client);
        sessions_page::adopt::drop_departed_callbacks(app, state);
    }
    app.set_session_id(state.session.id.clone());
    match mode {
        Adopt::Live | Adopt::Resync => message_queue::reconcile_snapshot(app, client, state),
        Adopt::Replace | Adopt::Rewind => message_queue::adopt(app, state.turn_queue.as_ref()),
        Adopt::Handoff => {}
    }
    match mode {
        Adopt::Live => app.view.transcript.load_live_snapshot(state),
        Adopt::Handoff => {}
        Adopt::Replace | Adopt::Rewind | Adopt::Resync => load_history(app, state, mode),
    }
    crate::worktree::track_state(app, state);
    if mode != Adopt::Handoff {
        // Only a new session attaches: a resync or a rewind must not show a dismissed resume prompt again.
        crate::goal::adopt(app, state.session.goal.clone(), mode == Adopt::Replace);
        let turns = state.turns.as_deref();
        crate::goal::sync_running_turn(app, &state.session.id, turns);
    }
    crate::background_work::adopt_state(app, state);
    crate::loops::adopt_state(app, state);
    // A response's state may predate a callback delivered since: only stream-ordered reads prune.
    let ordered = matches!(mode, Adopt::Live | Adopt::Resync);
    if let Some(active) = state.active_callbacks.as_deref().filter(|_| ordered) {
        approval::reconcile_snapshot(app, &state.session.id, active);
        let history = state.history.as_deref().unwrap_or_default();
        question_app::reconcile_snapshot(app, &state.session.id, state.event_id, active, history);
    }
    sync_retrying_label(app, state);
    app.expand_rebuilt_tools();
    app.subagents.seed_snapshot(state.child_sessions.clone());
    match mode {
        Adopt::Live | Adopt::Rewind | Adopt::Handoff => {}
        Adopt::Replace => subagents::reset_views(app),
        Adopt::Resync => subagents::schedule_refresh(app),
    }
    // A viewed child the state no longer lists closes here.
    subagents::refresh(app);
}

/// Adopt `state`, then follow its folder from the one shown before, which the worktree tracking moves.
pub fn adopt_following_cwd(
    app: &mut App,
    client: &Arc<Client>,
    state: &PublicSessionState,
    mode: Adopt,
) {
    let shown = (
        app.session.cwd.clone(),
        app.session.agent_config.cwd.clone(),
    );
    adopt(app, client, state, mode);
    if let Some(cwd) = state.session.cwd.clone() {
        (app.session.cwd, app.session.agent_config.cwd) = shown;
        crate::cwd::follow(app, cwd);
    }
}

fn load_history(app: &mut App, state: &PublicSessionState, mode: Adopt) {
    match mode {
        // The same session read again: a page with older history before it may not hold the
        // newest todo effect, so it keeps the known list unless it brings one.
        Adopt::Resync if state.history_before_cursor.is_some() => {
            app.todo_tracker.follow_history(state.history.as_ref());
        }
        Adopt::Rewind => {}
        _ => app.todo_tracker.seed_from_history(state.history.as_ref()),
    }
    if mode != Adopt::Resync {
        // Every history row is rebuilt fresh, so manual expansion resets to the fold flag.
        app.view.expanded.clear();
        let history = state.history.as_ref();
        if app.session.session_log_enabled && history.is_some_and(|rows| !rows.is_empty()) {
            app.session.session_persisted = true;
        }
    }
    sessions_page::load_history(app, state);
}

/// A snapshot with `retrying` set swaps
/// the label in; a null one restores only when the label currently says Retrying.
pub fn sync_retrying_label(app: &mut App, state: &PublicSessionState) {
    if !matches!(app.session.status, Status::Generating { .. }) {
        return;
    }
    match state.retrying {
        Some(_) => app
            .view
            .loading
            .set_label(ui::loading::RETRYING_LOADING_STATUS),
        None => {
            if app.view.loading.label() == ui::loading::RETRYING_LOADING_STATUS {
                app.view
                    .loading
                    .set_label(ui::loading::DEFAULT_LOADING_STATUS);
            }
        }
    }
}
