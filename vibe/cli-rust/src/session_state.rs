//! Adopt a `PublicSessionState`: a live snapshot of the attached session, or one that replaces it
//! (a handoff to another session, or a `connection/resync` read).

use std::sync::Arc;

use crate::app::{App, Status};
use crate::server::{Client, PublicSessionState};
use crate::{approval, message_queue, sessions_page, subagents, ui};

/// How a state lands on what the client already shows.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Adopt {
    /// ADR 0009: a live same-session snapshot keeps the loaded contiguous prefix and merges its page.
    Live,
    /// A handoff to another session replaces the history and the child views.
    Replace,
    /// A `connection/resync` read of the same session replaces the history; an open child view
    /// stays and reads its child again (child views read their history, they do not follow events),
    /// and the goal is not attached again.
    Resync,
}

/// Apply `state` to the transcript, queue, callbacks and every per-session tracker.
pub fn adopt(app: &mut App, client: &Arc<Client>, state: &PublicSessionState, mode: Adopt) {
    message_queue::reconcile_snapshot(app, client, state);
    match mode {
        Adopt::Live => app.view.transcript.load_live_snapshot(state),
        Adopt::Replace | Adopt::Resync => {
            // The same session read again: a page with older history before it may not hold the
            // newest todo effect, so it keeps the known list unless it brings one.
            if mode == Adopt::Resync && state.history_before_cursor.is_some() {
                app.todo_tracker.follow_history(state.history.as_ref());
            } else {
                app.todo_tracker.seed_from_history(state.history.as_ref());
            }
            sessions_page::load_history(app, state);
        }
    }
    crate::worktree::adopt_state(app, state);
    // Only a handoff attaches: a resync must not show a dismissed resume prompt again.
    crate::goal::adopt(app, state.session.goal.clone(), mode == Adopt::Replace);
    let turns = state.turns.as_deref();
    crate::goal::sync_running_turn(app, &state.session.id, turns);
    crate::background_work::adopt_state(app, state);
    crate::loops::adopt_state(app, state);
    if let Some(active) = state.active_callbacks.as_deref() {
        approval::reconcile_snapshot(app, &state.session.id, active);
    }
    sync_retrying_label(app, state);
    app.expand_rebuilt_tools();
    app.subagents.seed_snapshot(state.child_sessions.clone());
    match mode {
        Adopt::Live => {}
        Adopt::Replace => subagents::reset_views(app),
        Adopt::Resync => subagents::schedule_refresh(app),
    }
    // A viewed child the state no longer lists closes here.
    subagents::refresh(app);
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
