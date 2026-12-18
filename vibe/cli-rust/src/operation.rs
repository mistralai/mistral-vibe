//! The one session operation in flight (`/compact`, `/clear`, `/retry`, a rewind summary): gates and replies check it.

use crate::app::App;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    /// `holds_prompts`: started from the waiting list, so prompts typed meanwhile wait for it.
    Compact {
        holds_prompts: bool,
    },
    Summarize,
    Clear,
    Retry,
}

/// What runs, on which session, under which ticket: a reply applies only while its ticket is in flight.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Operation {
    pub kind: Kind,
    pub session_id: String,
    pub ticket: u64,
    /// The turn a `/retry` started, once its `turn/start` answered: the operation lasts until it starts.
    pub turn_id: Option<String>,
    /// Past its deadline: other actions run again, and its reply still applies when it lands.
    pub overdue: bool,
}

/// Claim the in-flight slot for `kind` on the attached session; `None` without a session or while another runs.
pub fn begin(app: &mut App, kind: Kind) -> Option<Operation> {
    if app.operation.is_some() {
        return None;
    }
    let session_id = app.session.session_id.clone()?;
    app.operation_tickets += 1;
    let operation = Operation {
        kind,
        session_id,
        ticket: app.operation_tickets,
        turn_id: None,
        overdue: false,
    };
    app.operation = Some(operation.clone());
    Some(operation)
}

/// End `operation` if it is still in flight; false when its reply no longer applies, since another session attached meanwhile.
pub fn finish(app: &mut App, operation: &Operation) -> bool {
    if app.operation.as_ref().map(|current| current.ticket) != Some(operation.ticket) {
        return false;
    }
    app.operation = None;
    true
}

/// The `/retry` turn was accepted: it stays in flight until `turn_id` starts; an answer naming none ends it.
pub fn await_turn(app: &mut App, operation: &Operation, turn_id: Option<String>) {
    let Some(current) = app
        .operation
        .as_mut()
        .filter(|op| op.ticket == operation.ticket)
    else {
        return;
    };
    if turn_id.is_none() {
        app.operation = None;
        return;
    }
    current.turn_id = turn_id;
    settle_retry(app);
}

/// End a `/retry` whose named turn already started, its rows shown: before its answer, or while events were dropped.
pub fn settle_retry(app: &mut App) {
    let started = app
        .operation
        .as_ref()
        .filter(|op| op.kind == Kind::Retry)
        .and_then(|op| op.turn_id.as_deref())
        .is_some_and(|id| {
            app.session.active_turn_id.as_deref() == Some(id) || app.view.transcript.has_turn(id)
        });
    if started {
        app.operation = None;
    }
}

/// Whether the turn starting or ending is the `/retry` in flight, ending it: the one its answer named, or before that
/// answer any turn outside the queue, as its own turn's events can land before the answer.
pub fn take_retry(app: &mut App, turn_id: Option<&str>, unqueued: bool) -> bool {
    let Some(current) = app.operation.as_ref().filter(|op| op.kind == Kind::Retry) else {
        return false;
    };
    let ours = match current.turn_id.as_deref() {
        Some(id) => turn_id == Some(id),
        None => unqueued,
    };
    if ours {
        app.operation = None;
    }
    ours
}

/// Whether a `/retry` in flight was answered with the turn it waits for.
pub fn retry_named(app: &App) -> bool {
    app.operation
        .as_ref()
        .is_some_and(|op| op.kind == Kind::Retry && op.turn_id.is_some())
}

/// Whether the operation in flight holds other actions back: past its deadline it no longer does.
pub fn blocks(app: &App) -> bool {
    app.operation.as_ref().is_some_and(|op| !op.overdue)
}

/// The reply of `operation` is late: other actions run meanwhile, as the server may still be working.
pub fn overdue(app: &mut App, operation: &Operation) {
    if let Some(current) = app
        .operation
        .as_mut()
        .filter(|op| op.ticket == operation.ticket)
    {
        current.overdue = true;
    }
}

/// A compaction or a rewind summary rewrites the history: the spinner runs and prompts are not optimistic.
pub fn compacting(app: &App) -> bool {
    matches!(
        app.operation.as_ref().map(|current| current.kind),
        Some(Kind::Compact { .. } | Kind::Summarize)
    )
}

/// A compaction the waiting list started: prompts typed meanwhile wait for it.
pub fn holds_prompts(app: &App) -> bool {
    matches!(
        app.operation.as_ref().map(|current| current.kind),
        Some(Kind::Compact {
            holds_prompts: true
        })
    )
}
