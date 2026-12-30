//! `connection/resync`: the shared server stopped forwarding this connection's notifications while
//! it was not reading (Ctrl-Z, a frozen terminal), then caught up. Read the held session again and
//! keep its events aside until the read answers (the answer comes on its own channel, so events
//! sent after it may arrive first), then drop the ones the read covers: ids at or below its
//! `eventId`. The notification stream keeps draining meanwhile, and a read that does not answer
//! in time counts as a failed one. Startup fences the handshake's state the same way.

mod adopt;
mod answer;
mod gate;
mod read;
mod startup;

use std::sync::Arc;
use std::time::Duration;

use crate::app::{App, Status};
use crate::server::{notification, Client, Notification, PublicSessionState};

pub use answer::apply_event;
pub use gate::intercept;
use read::catch_up;
pub use startup::started;

/// Failed reads tried before giving up on catching up.
const MAX_READS: u8 = 2;
/// How long one read may take before it counts as failed.
pub const READ_TIMEOUT: Duration = Duration::from_secs(10);
/// Events kept aside behind one read. Past either cap they are let go, the read's answer is set
/// aside, and the session is read once more (that read, sent after them, covers them).
pub const MAX_HELD: usize = 4096;
/// The same bytes cap as the reader's backlog, counted on each event's params.
pub const MAX_HELD_BYTES: usize = crate::server::reader::BACKLOG_MAX_BYTES;

/// Where this client is in catching up with its held session.
#[derive(Debug)]
pub enum Gate {
    /// Session events wait for the handshake's state as they wait for a read, in `held`; `resync`
    /// once a `connection/resync` came or events were let go past the caps: that state is read
    /// again once adopted.
    Starting {
        held: Held,
        resync: bool,
    },
    Idle,
    /// A resync came during a `/clear`: run it once the clear settled.
    Deferred,
    /// Read number `read` of `session_id` is in flight; session events wait in `held`, in order.
    /// `lossy` once events were let go past the caps: the read's answer, older than them, is set
    /// aside and the session is read again.
    Reading {
        session_id: String,
        attempt: u8,
        read: u64,
        held: Held,
        lossy: bool,
        /// The answer of an earlier read of this session that was lossy, with its number: adopted
        /// only if no later read lands.
        set_aside: Option<(u64, Box<PublicSessionState>)>,
    },
    /// The read answered at `event_id`: that session's events up to it are already in.
    Caught {
        session_id: String,
        event_id: u64,
    },
}

impl Default for Gate {
    fn default() -> Self {
        Self::Starting {
            held: Held::default(),
            resync: false,
        }
    }
}

/// Session events kept aside while a read is in flight, in order, with their size. Each says
/// whether it was received, that is applied up to the gate (`event_handler::apply_notification`),
/// or stored unapplied, as the worktree wait does.
#[derive(Clone, Debug, Default)]
pub struct Held {
    events: Vec<(Notification, bool)>,
    bytes: usize,
}

/// The read's answer, back on the main thread.
pub enum Event {
    Read {
        session_id: String,
        read: u64,
        state: Result<Box<PublicSessionState>, String>,
    },
    /// The session's runtime: the `runtime/updated` notifications were dropped with the rest.
    Runtime {
        session_id: String,
        generation: u64,
        /// The stats generation when the read was sent.
        stats: u64,
        /// 1 for the first read, 2 for the one sent again after it failed.
        attempt: u8,
        runtime: serde_json::Value,
    },
}

/// Notifications that belong to a session's event stream, numbered by the session's own
/// `eventId`: a read covers those up to its own.
const SESSION_EVENTS: &[&str] = &[
    notification::SESSION_SNAPSHOT,
    notification::SESSION_UPDATED,
    notification::HISTORY_ENTRY_ADDED,
    notification::HISTORY_ENTRY_UPDATED,
    notification::TURN_STARTED,
    notification::TURN_COMPLETED,
    notification::TURN_QUEUE_UPDATED,
    notification::SESSION_STATS_UPDATED,
    notification::SESSION_COMPACTED,
    notification::SESSION_CONTEXT_CLEARED,
    notification::CHILD_SESSION_UPDATED,
];

/// Session notifications numbered apart from the session's events: they wait for the read like
/// the others, then apply whatever their id (each one inserts or replaces its artifact).
const UNSEQUENCED_EVENTS: &[&str] = &[
    notification::ARTIFACTS_CREATED,
    notification::ARTIFACTS_UPDATED,
    notification::ARTIFACTS_DISMISSED,
];

/// The server caught up after dropping notifications: renew the lease watch, read the held
/// session again.
pub fn on_resync(app: &mut App, client: &Arc<Client>) {
    app.older_history.forget_refusal();
    // Lease updates apply before the session exists (the startup picker), so renew it first.
    crate::sessions_page::leases::resubscribe(app, client);
    if let Gate::Starting { resync, .. } = &mut app.session.resync {
        if matches!(app.session.status, Status::Starting) {
            tracing::debug!("connection/resync during startup; resyncing once ready");
            *resync = true;
            return;
        }
    }
    // The screen shows a session `/clear` has not settled yet: read once it has.
    if crate::commands::clear::in_flight(app) {
        tracing::debug!("connection/resync during a /clear; resyncing once it settles");
        app.session.resync = Gate::Deferred;
        return;
    }
    catch_up(app, client);
}

/// Whether a session read is in flight, with the session events it covers held.
pub fn reading(app: &App) -> bool {
    matches!(app.session.resync, Gate::Reading { .. })
}

/// Read the current session again, its events held until the read lands, without
/// the connection-level renewals `on_resync` also runs; it covers a resync deferred meanwhile.
pub fn read_session_again(app: &mut App, client: &Arc<Client>) {
    app.session.resync = Gate::Idle;
    catch_up(app, client);
}

/// A resync deferred during a `/clear`, run once the clear settled.
pub fn run_deferred(app: &mut App, client: &Arc<Client>) {
    if matches!(app.session.resync, Gate::Deferred) {
        app.session.resync = Gate::Idle;
        catch_up(app, client);
    }
}

/// A newer runtime is coming or came (`runtime/updated`): an earlier read's answer is stale.
pub fn runtime_changed(app: &mut App) -> u64 {
    app.session.runtime_generation = app.session.runtime_generation.wrapping_add(1);
    app.session.runtime_generation
}
