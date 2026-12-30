//! Closing the questions the server no longer holds open: a stopped or left session's, or one settled elsewhere.

use std::collections::{HashMap, HashSet};

use serde::Deserialize;
use serde_json::Value;

use crate::app::{App, Asked};
use crate::commands::submission::new_message_id;
use crate::resync::Gate;
use crate::server::{
    open_callback_ids, CallbackAddress, ChildSessionUpdatedParams, PublicChildSession,
    SessionStatus, SettledCallback,
};
use crate::transcript::local;

use super::{dismiss, QuestionSource};

const STOPPED_NOTICE: &str = "Question closed: the subagent stopped before you answered";
const CLOSED_NOTICE: &str = "Question closed before you answered";

/// A child without a running turn has no open callback: its questions can no longer be answered.
/// The update is numbered `event_id` in the shown session's events; a question asked after it is
/// left.
pub fn on_child_updated(app: &mut App, child: &PublicChildSession, event_id: Option<u64>) {
    close_stopped_child(app, child, |asked| {
        event_id
            .zip(asked)
            .is_none_or(|(at, asked)| at > asked.root_after)
    });
}

/// A `session/childSessionUpdated` of the shown session, applied to its child's questions as it
/// is received, before the resync or startup gate holds the event, and not when the gate replays
/// it: a stop the read's state covers is dropped there, the read keeps a question asked while it
/// was in flight, and a question asked while the gate held the stop is newer than it.
pub fn on_child_session_updated(app: &mut App, params: &Value) {
    if params["sessionId"].as_str().is_some_and(|id| {
        app.session
            .session_id
            .as_deref()
            .is_some_and(|shown| shown != id)
    }) {
        return;
    }
    let Ok(updated) = ChildSessionUpdatedParams::deserialize(params) else {
        return;
    };
    on_child_updated(app, &updated.child_session, params["eventId"].as_u64());
}

/// The state resync read number `read` answered lists its children's statuses: the questions of
/// one stopped are closed as its live update closes them. A child numbers its own events, which
/// the root's state cannot be ordered against, so a question whose `callback/call` came while that
/// read or a later one was in flight may postdate the state and stays open. A live snapshot needs
/// none of this: the server sends it with a `session/childSessionUpdated` per changed child.
pub fn reconcile_children(app: &mut App, read: u64, children: &[PublicChildSession]) {
    for child in children {
        close_stopped_child(app, child, |asked| {
            asked
                .and_then(|asked| asked.during_read)
                .is_none_or(|during| during < read)
        });
    }
}

/// Close the questions of `child` when it stopped, those `asked_before` keeps by when they were
/// first asked.
fn close_stopped_child(
    app: &mut App,
    child: &PublicChildSession,
    asked_before: impl Fn(Option<Asked>) -> bool,
) {
    if !matches!(
        child.status,
        SessionStatus::Idle | SessionStatus::Failed | SessionStatus::Archived
    ) {
        return;
    }
    let closed = close_where(app, |address, asked| {
        address.session_id.as_deref() == Some(child.id.as_str()) && asked_before(asked)
    });
    if !closed.is_empty() {
        local::add_command_warning(&mut app.view.transcript, &new_message_id(), STOPPED_NOTICE);
    }
}

/// Close the questions of the sessions `gone` names, unanswered; true when an open or queued one
/// closed.
pub fn dismiss_sessions(app: &mut App, gone: impl Fn(Option<&str>) -> bool) -> bool {
    !close_where(app, |address, _| gone(address.session_id.as_deref())).is_empty()
}

/// A callback answered by another client, cancelled or expired closes its question, or the answer
/// in flight for it; one closed unanswered says so. Called before the resync gate
/// holds the event: a question queued meanwhile must not open once its settlement is dropped as
/// covered. Only a question of the settlement's session matches: sessions asking under the same
/// reused id stay apart. A settlement at or before a question's first ask, in its session's
/// events, is an earlier question's under the same id, and leaves it.
pub fn on_history_entry_updated(app: &mut App, entry: Option<&Value>, params: &Value) {
    let Some(settled) = SettledCallback::read(entry, params) else {
        return;
    };
    let shown = app.session.session_id.clone();
    let settled_in = params["sessionId"].as_str();
    // A callback from an older server without a session is the shown session's.
    let of_session = |session: Option<&str>| {
        settled_in.is_none_or(|settled_in| session.or(shown.as_deref()) == Some(settled_in))
    };
    // Ordered against the first asks of its own session, which numbers the event.
    let settled_at = params["eventId"].as_u64().filter(|_| settled_in.is_some());
    let earlier = |first: Option<Asked>| {
        settled_at
            .zip(first)
            .is_some_and(|(at, first)| at <= first.after)
    };
    // Callback ids are taken as unique within a session, except that two questions of one turn
    // under a tool call id the provider reuses share one.
    let closed = close_where(app, |address, asked| {
        address.callback_id == settled.callback_id
            && of_session(address.session_id.as_deref())
            && !earlier(asked)
    });
    if let Some(QuestionSource::Callback(address)) = closed.first() {
        say_unanswered(app, address, settled.status());
    }
}

/// Say a question closed unanswered when its callback was cancelled or expired.
fn say_unanswered(app: &mut App, address: &CallbackAddress, status: Option<&str>) {
    if !matches!(status, Some("cancelled" | "expired")) {
        return;
    }
    let subagent = address
        .session_id
        .as_deref()
        .is_some_and(|id| Some(id) != app.session.session_id.as_deref());
    let notice = if subagent && status == Some("cancelled") {
        STOPPED_NOTICE
    } else {
        CLOSED_NOTICE
    };
    local::add_command_warning(&mut app.view.transcript, &new_message_id(), notice);
}

/// A snapshot at `event_id` lists the open callbacks of `session_id`: its questions missing from
/// them were settled, answered here or not. A question whose `callback/call` first came after an event newer than the
/// snapshot was asked after it was taken (a `callback/call` applies at once while a resync read
/// is in flight) and stays open; one a rejected answer reopened keeps its first ask, since the
/// server held it open from then on.
/// One its newest `history` entry shows cancelled or expired says so, once: the
/// `history/entryUpdated` the snapshot covers is not applied after it.
pub fn reconcile_snapshot(
    app: &mut App,
    session_id: &str,
    event_id: u64,
    active_callbacks: &[Value],
    history: &[Value],
) {
    let open_ids = open_callback_ids(active_callbacks);
    // Oldest first: a later entry of a reused callback id replaces an earlier one.
    let newest: HashMap<&str, &Value> = history
        .iter()
        .filter(|entry| entry["type"] == "callback")
        .filter_map(|entry| Some((entry["callbackId"].as_str()?, entry)))
        .collect();
    let settled = |callback_id: &str| {
        let entry = newest.get(callback_id)?;
        SettledCallback::read(Some(entry), &Value::Null)
    };
    let closed = close_where(app, |address, asked| {
        address.session_id.as_deref().unwrap_or(session_id) == session_id
            && !open_ids.contains(address.callback_id.as_str())
            && asked.is_none_or(|asked| asked.after <= event_id)
    });
    let mut said = HashSet::new();
    for QuestionSource::Callback(address) in &closed {
        if !said.insert(address.callback_id.as_str()) {
            continue;
        }
        let status = settled(&address.callback_id).and_then(|settled| settled.status());
        say_unanswered(app, address, status);
    }
}

/// Keep the newest `eventId` each session sent; called before a resync read may hold the event
/// back.
pub fn note_event(app: &mut App, params: &Value) {
    let (Some(session_id), Some(event_id)) =
        (params["sessionId"].as_str(), params["eventId"].as_u64())
    else {
        return;
    };
    let newest = app
        .question_app
        .received_events
        .entry(session_id.to_owned())
        .or_default();
    *newest = (*newest).max(event_id);
}

/// Record when the question from `source` arrived: after the newest event its session sent, and
/// whether a resync read was in flight; a rejected answer reopening it passes when it was `first`
/// asked.
pub(super) fn note_asked(app: &mut App, source: &QuestionSource, first: Option<Asked>) {
    let QuestionSource::Callback(address) = source;
    let key = ask_key(app.session.session_id.as_deref(), address);
    let received = |session: Option<&str>| {
        session
            .and_then(|session| app.question_app.received_events.get(session))
            .copied()
            .unwrap_or_default()
    };
    let asked = first.unwrap_or_else(|| Asked {
        after: received(Some(&key.0)),
        root_after: received(app.session.session_id.as_deref()),
        during_read: match &app.session.resync {
            Gate::Reading { read, .. } => Some(*read),
            _ => None,
        },
    });
    app.question_app.asked.insert(key, asked);
}

/// When the question from `source` was first asked.
pub(super) fn first_asked(app: &App, source: &QuestionSource) -> Option<Asked> {
    let QuestionSource::Callback(address) = source;
    let key = ask_key(app.session.session_id.as_deref(), address);
    app.question_app.asked.get(&key).copied()
}

/// A question's `(session id, callback id)`; a callback from an older server without a session is
/// the shown session's.
pub(super) fn ask_key(shown: Option<&str>, address: &CallbackAddress) -> (String, String) {
    let session = address.session_id.as_deref().or(shown).unwrap_or_default();
    (session.to_owned(), address.callback_id.clone())
}

/// Forget when the questions no longer open or queued were asked.
pub(super) fn forget_closed(app: &mut App) {
    let shown = app.session.session_id.clone();
    let state = &mut app.question_app;
    let live: HashSet<(String, String)> = state
        .pending
        .iter()
        .map(|(source, _)| source)
        .chain(state.source.iter().filter(|_| state.open))
        .map(|QuestionSource::Callback(address)| ask_key(shown.as_deref(), address))
        .collect();
    state.asked.retain(|key, _| live.contains(key));
}

/// Close every question whose callback `closes` picks, given when it was first asked: the open
/// one, the queued ones and the answers in flight, whose failed reply then reopens nothing. Every
/// path closing a question goes through here. Returns the open and queued ones, closed unanswered.
fn close_where(
    app: &mut App,
    closes: impl Fn(&CallbackAddress, Option<Asked>) -> bool,
) -> Vec<QuestionSource> {
    let shown = app.session.session_id.clone();
    let asked = app.question_app.asked.clone();
    app.question_app
        .answering
        .retain(|_, sent| !closes(&sent.address, Some(sent.first_asked)));
    dismiss_where(app, |address| {
        closes(
            address,
            asked.get(&ask_key(shown.as_deref(), address)).copied(),
        )
    })
}

/// Close the open and queued questions whose callback `matches`, unanswered, and return them.
fn dismiss_where(app: &mut App, matches: impl Fn(&CallbackAddress) -> bool) -> Vec<QuestionSource> {
    let state = &app.question_app;
    // Queued ones first: closing the open one shows the next queued question.
    let stale: Vec<QuestionSource> = state
        .pending
        .iter()
        .map(|(source, _)| source)
        .chain(state.source.iter().filter(|_| state.open))
        .filter(|QuestionSource::Callback(address)| matches(address))
        .cloned()
        .collect();
    for source in &stale {
        dismiss(app, source);
    }
    stale
}
