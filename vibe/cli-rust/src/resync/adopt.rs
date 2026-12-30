//! Adopting a read state and following the turn it ended or started.

use std::sync::Arc;

use crate::app::{App, Status};
use crate::server::{Client, PublicSessionState, PublicTurn};
use crate::session_state::{self, Adopt};

/// The `turn/completed` or user entry that arms or drops `/retry` was dropped with the rest. A
/// turn started meanwhile drops the offer; the read's newest turn, when it ended during the pause
/// (running before it, or never seen at all), settles `/retry` as its `turn/completed` would. An
/// offer for an earlier turn goes first; one for a turn already settled stays as it is. A turn
/// Esc interrupted counts as running before the read.
fn follow_retry(
    app: &mut App,
    client: &Arc<Client>,
    newest: Option<PublicTurn>,
    unseen: bool,
    previous: Option<&str>,
    active: Option<&str>,
) {
    if active.is_some() {
        if previous != active {
            crate::commands::retry::cancel(app);
        }
        return;
    }
    let Some(turn) = newest else {
        return;
    };
    // Esc stops tracking the turn it interrupts; its dropped completion still settles it.
    let followed = previous.or(app.session.interrupted_turn.as_deref());
    if !unseen && followed != turn.id.as_deref() {
        return;
    }
    if turn.id.is_some() && app.session.resync_settled_turn == turn.id {
        return;
    }
    app.session.resync_settled_turn = turn.id.clone();
    app.session.interrupted_turn = None;
    if app.session.can_retry {
        crate::commands::retry::cancel(app);
    }
    // As on `turn/completed`: a cut-off stream continues silently within its budget.
    if crate::commands::retry::auto_continue_incomplete_stream(app, client, &turn) {
        return;
    }
    crate::event_handler::settle_turn_end(app, client, &turn);
}

/// An interrupt whose turn ended while events were dropped settles its take-back as the turn's
/// completion would have: its prompt comes back, or the marker the take-back skipped is mounted.
fn settle_take_back(
    app: &mut App,
    client: &Arc<Client>,
    newest: Option<&PublicTurn>,
    previous: Option<&str>,
    active: Option<&str>,
) {
    let still_running = active.is_some() && (previous.is_none() || previous == active);
    if !app.session.taking_back || app.session.take_back_sent || still_running {
        return;
    }
    // Esc stops tracking the turn it interrupts, so the read's newest turn is the one taken back.
    let turn_id = previous.or_else(|| newest.and_then(|turn| turn.id.as_deref()));
    let status = newest
        .filter(|turn| turn_id.is_some() && turn.id.as_deref() == turn_id)
        .and_then(PublicTurn::status);
    crate::rewind::turn_settled(app, client, turn_id, status);
}

/// Replace what is shown with `state`, and follow its turn: a turn that ended while events were
/// dropped leaves the session ready, one that started shows the loader. A `!` command whose
/// answer came before its final entry ends on the entry the read brings; one with no entry in the
/// read is settled after the events kept beside it replay.
/// Adopt the state read number `read` answered.
pub(super) fn adopt(app: &mut App, client: &Arc<Client>, state: &PublicSessionState, read: u64) {
    let newest = state
        .turns
        .as_deref()
        .and_then(<[serde_json::Value]>::last)
        .map(crate::utils::json::read::<PublicTurn>);
    // Checked before the read replaces the rows: a turn none of them belongs to ran in the pause.
    let unseen = newest
        .as_ref()
        .and_then(|turn| turn.id.as_deref())
        .is_some_and(|id| !app.view.transcript.has_turn(id));
    let previous = app.session.active_turn_id.clone();
    // A `session/updated` that moved the session to another folder was dropped with the rest.
    session_state::adopt_following_cwd(app, client, state, Adopt::Resync);
    crate::question_app::reconcile_children(app, read, &state.child_sessions);
    let active = state
        .session
        .status
        .as_ref()
        .and_then(|status| status.active_turn_id.as_deref());
    // A sent prompt is busy before its turn has an id: one that ran within the pause left no id.
    let busy_without_turn = active.is_none()
        && previous.is_none()
        && matches!(app.session.status, Status::Generating { .. });
    if previous.as_deref() != active || busy_without_turn {
        crate::event_handler::adopt_active_turn(app, state);
        session_state::sync_retrying_label(app, state);
    }
    // Once the read's turn is adopted: an ended `!` settles the busy state against it.
    crate::program_status::shell_history_updated(app);
    settle_take_back(app, client, newest.as_ref(), previous.as_deref(), active);
    follow_retry(app, client, newest, unseen, previous.as_deref(), active);
    // A `/retry` whose turn started while events were dropped is no longer in flight.
    crate::operation::settle_retry(app);
    if let Some(title) = state.session.title.as_deref() {
        app.terminal_notifier.set_default_title(title);
    }
}
