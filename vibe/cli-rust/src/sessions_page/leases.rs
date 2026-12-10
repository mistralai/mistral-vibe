//! Which sessions another Vibe process, or another CLI on the shared app server, holds open, watched once per process.

use std::collections::HashMap;
use std::sync::Arc;

use serde_json::{json, Value};

use super::Event;
use crate::app::App;
use crate::server::proto_holder::HolderLabel;
use crate::server::{method, Client};

/// The locked sessions, each with the client the shared app server says holds it.
pub type Locks = HashMap<String, Option<HolderLabel>>;

/// Watch the session leases once per process, so the locks are warm before the page opens.
pub fn subscribe(app: &mut App, client: &Arc<Client>) {
    watch(app, client, false);
}

/// Subscribe; a `renew` that fails keeps the locks already known rather than clear them (held
/// sessions send no update that would bring them back). The failed subscribe also cancels the
/// old watch on the server, so no update comes at all: the next page load subscribing again is
/// the only way back.
fn watch(app: &mut App, client: &Arc<Client>, renew: bool) {
    if app.sessions_page.subscribed || app.events.is_none() {
        return;
    }
    app.sessions_page.subscribed = true;
    // Notifications recorded before this subscribe are older than its snapshot: only those that
    // come while it is in flight may override it. A watch that ended before it does not stop
    // this one's snapshot.
    app.sessions_page.lease_notified.clear();
    app.sessions_page.lease_ended = false;
    app.sessions_page.lease_watch += 1;
    let watch = app.sessions_page.lease_watch;
    let own_pid = client.server_pid();
    let current = app.session.session_id.clone();
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let snapshot = match client
            .request(method::SESSION_LEASE_SUBSCRIBE, json!({}))
            .await
        {
            Ok(value) => Some(held(&value, own_pid, current.as_deref())),
            // A pre-lease server or replay fixture has no watch; resume stays authoritative.
            Err(error) => {
                tracing::debug!(%error, renew, "session lease subscribe failed");
                (!renew).then(Locks::new)
            }
        };
        Event::Leases {
            watch,
            held: snapshot,
        }
    });
}

/// Watch again after a `connection/resync`: lease updates were dropped with the rest, so the
/// new subscribe answer is authoritative, under any update that races it.
pub fn resubscribe(app: &mut App, client: &Arc<Client>) {
    if !app.sessions_page.subscribed {
        return;
    }
    app.sessions_page.subscribed = false;
    watch(app, client, true);
}

/// One `session/lease/updated` notification: the lock set follows it.
pub fn on_updated(app: &mut App, client: &Client, params: &Value) {
    let Some(id) = params.get("sessionId").and_then(Value::as_str) else {
        return;
    };
    let is_current = app.session.session_id.as_deref() == Some(id);
    let id = id.to_owned();
    let holder = params.get("leaseHolder");
    let locked = lease_locked(holder, client.server_pid(), is_current);
    // Recorded before the subscribe answer, which can arrive later on its own channel.
    app.sessions_page.lease_notified.insert(id.clone());
    if locked {
        app.sessions_page.locked.insert(id, client_of(holder));
    } else {
        app.sessions_page.locked.remove(&id);
    }
}

/// The lease watch died; stale locks are worse than none.
pub fn on_ended(app: &mut App) {
    app.sessions_page.locked.clear();
    app.sessions_page.lease_ended = true;
}

/// A subscribe snapshot under newer lease notifications; ignored after the watch ends.
pub fn apply_snapshot(app: &mut App, mut snapshot: Locks) {
    let page = &mut app.sessions_page;
    if page.lease_ended {
        return;
    }
    snapshot.retain(|id, _| !page.lease_notified.contains(id));
    snapshot.extend(
        page.lease_notified
            .iter()
            .filter_map(|id| Some((id.clone(), page.locked.get(id)?.clone()))),
    );
    page.locked = snapshot;
}

/// The sessions a `session/lease/subscribe` snapshot holds elsewhere.
pub fn held(value: &Value, own_pid: Option<u32>, current: Option<&str>) -> Locks {
    value
        .get("held")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(|item| {
            let id = item.get("sessionId")?.as_str()?;
            let holder = item.get("leaseHolder");
            lease_locked(holder, own_pid, current == Some(id))
                .then(|| (id.to_owned(), client_of(holder)))
        })
        .collect()
}

/// Whether a lease held elsewhere locks the row: by another process, or, on
/// the shared app server, by another of its clients (`client`). This client's
/// own app-server holds leases of its own — the attached session, its
/// subagents, maintenance sweeps — that are not locks; its pid comes from
/// `initialize`. A missing or torn holder pid is not a lock either.
pub fn lease_locked(holder: Option<&Value>, own_pid: Option<u32>, is_current: bool) -> bool {
    let Some(pid) = holder
        .and_then(|holder| holder.get("processId"))
        .and_then(Value::as_u64)
        .and_then(|pid| u32::try_from(pid).ok())
    else {
        return false;
    };
    !is_current && (Some(pid) != own_pid || client_of(holder).is_some())
}

fn client_of(holder: Option<&Value>) -> Option<HolderLabel> {
    HolderLabel::from_value(holder.and_then(|holder| holder.get("client")))
}
