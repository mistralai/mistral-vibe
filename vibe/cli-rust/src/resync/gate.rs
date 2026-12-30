//! The event gate: which notifications apply, wait for the read, or are covered by it.

use std::sync::Arc;

use super::{catch_up, Gate, Held, MAX_HELD, MAX_HELD_BYTES, SESSION_EVENTS, UNSEQUENCED_EVENTS};
use crate::app::App;
use crate::server::{notification, Client, Notification, PublicSessionState};

/// What becomes of a notification while catching up.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Verdict {
    Apply,
    /// The read covers it.
    Drop,
    /// The read has not answered: it waits with the others.
    Hold,
}

/// Whether the gate took `event`: dropped as covered by the read, or kept aside until it answers.
pub fn intercept(app: &mut App, client: &Arc<Client>, event: &Notification) -> bool {
    // The user moved to another session during the read: read that one now rather than hold its
    // events until the first read answers or times out.
    if let Gate::Reading { session_id, .. } = &app.session.resync {
        if app.session.session_id.as_deref() != Some(session_id.as_str()) {
            tracing::debug!("session changed during the resync read; reading the current one");
            catch_up(app, client);
        }
    }
    match verdict(app, event) {
        Verdict::Apply => false,
        Verdict::Drop => true,
        Verdict::Hold => {
            let size = json_len(&event.params);
            let (held, lossy) = match &mut app.session.resync {
                Gate::Reading { held, lossy, .. } => (held, lossy),
                Gate::Starting { held, resync } => (held, resync),
                Gate::Idle | Gate::Deferred | Gate::Caught { .. } => return false,
            };
            if held.events.len() < MAX_HELD && held.bytes + size <= MAX_HELD_BYTES {
                held.events.push((event.clone(), true));
                held.bytes += size;
                return true;
            }
            tracing::debug!(
                events = held.events.len(),
                bytes = held.bytes,
                "too many events behind the session state; reading it again after them"
            );
            // All sent before the read that follows this one: it covers them, and what was let go
            // before too.
            *held = Held::default();
            *lossy = true;
            true
        }
    }
}

fn verdict(app: &mut App, event: &Notification) -> Verdict {
    // Caught up with a session the user has left: the cut-off is that session's only.
    if let Gate::Caught { session_id, .. } = &app.session.resync {
        if app.session.session_id.as_deref() != Some(session_id.as_str()) {
            app.session.resync = Gate::Idle;
        }
    }
    let method = event.method.as_str();
    // A compatibility notice the state's `retrying` covers; its last value may be stale.
    if method == notification::TURN_RETRYING {
        return match app.session.resync {
            Gate::Idle | Gate::Deferred => Verdict::Apply,
            _ => Verdict::Drop,
        };
    }
    let sequenced = SESSION_EVENTS.contains(&method);
    if !sequenced && !UNSEQUENCED_EVENTS.contains(&method) {
        return Verdict::Apply;
    }
    match &app.session.resync {
        Gate::Idle | Gate::Deferred => Verdict::Apply,
        // A session started without a handshake state (a test's) has none to wait for.
        Gate::Starting { .. } if app.session.status.is_started() => Verdict::Apply,
        Gate::Starting { .. } | Gate::Reading { .. } => Verdict::Hold,
        Gate::Caught { .. } if !sequenced => Verdict::Apply,
        Gate::Caught {
            session_id,
            event_id,
        } => {
            // Children have their own sequences: their open views read again instead.
            if event.params["sessionId"].as_str() != Some(session_id.as_str()) {
                return Verdict::Apply;
            }
            match event.params["eventId"].as_u64() {
                Some(id) if id <= *event_id => Verdict::Drop,
                Some(_) => {
                    app.session.resync = Gate::Idle;
                    Verdict::Apply
                }
                None => Verdict::Apply,
            }
        }
    }
}

/// Give up catching up: the events kept aside apply now, in order, and later ones as they come.
pub(super) fn release(app: &mut App, client: &Arc<Client>) {
    let held = take_held(app);
    app.session.resync = Gate::Idle;
    replay(app, client, held);
}

pub(super) fn take_held(app: &mut App) -> Held {
    match &mut app.session.resync {
        Gate::Reading { held, .. } | Gate::Starting { held, .. } => std::mem::take(held),
        Gate::Idle | Gate::Deferred | Gate::Caught { .. } => Held::default(),
    }
}

/// The lossy answer set aside for `session_id`, if any.
pub(super) fn take_set_aside(
    app: &mut App,
    session_id: &str,
) -> Option<(u64, Box<PublicSessionState>)> {
    match &mut app.session.resync {
        Gate::Reading {
            session_id: reading,
            set_aside,
            ..
        } if reading == session_id => set_aside.take(),
        _ => None,
    }
}

/// The size of `params` as JSON, without building the text.
pub(super) fn json_len(params: &serde_json::Value) -> usize {
    struct Count(usize);
    impl std::io::Write for Count {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0 += bytes.len();
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    let mut count = Count(0);
    let _ = serde_json::to_writer(&mut count, params);
    count.0
}

/// Apply events kept aside, through the gate as it stands now: one never received as it is
/// received now.
pub(super) fn replay(app: &mut App, client: &Arc<Client>, held: Held) {
    for (event, received) in held.events {
        let applied = if received {
            crate::event_handler::apply_held_notification(app, client, &event)
        } else {
            crate::event_handler::apply_notification(app, client, &event)
        };
        if !applied {
            tracing::debug!(
                method = event.method,
                "held session event deferred after resync"
            );
        }
    }
}
