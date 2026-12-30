//! The health check of a shared-server connection: a row while a request goes unanswered, and the
//! verdict that the server is stuck, which reconnects as a crash does.

use std::time::{Duration, Instant, SystemTime};

use super::Running;
use crate::app::App;
use crate::clock;
use crate::server::{Client, Launch};
use crate::shared_server::heartbeat;
use crate::shared_server::reconnect::{health, Health, NOT_RESPONDING_AFTER};
use crate::transcript::local;

/// How often the steady loop checks the connection.
pub const CHECK_EVERY: Duration = Duration::from_secs(1);

/// What one check found.
#[derive(Debug, PartialEq, Eq)]
pub enum Checked {
    Unchanged,
    /// The not-answering row was mounted, updated or removed.
    Redraw,
    /// The server is stuck: drop the connection and reconnect, when the session can.
    Stuck,
}

/// Check `client`'s server at `now` (`wall` for the endpoint's mtime) against `stuck_after`, once
/// the session started: startup has its own waits, and a cold start may take its time.
pub fn check(
    app: &mut App,
    client: &Client,
    now: Instant,
    wall: SystemTime,
    stuck_after: Duration,
) -> Checked {
    let Some(target) = app.reconnect.target.as_ref() else {
        return Checked::Unchanged;
    };
    if !app.session.status.is_started() {
        return Checked::Unchanged;
    }
    let untouched = target
        .endpoint
        .as_ref()
        .and_then(|endpoint| heartbeat::untouched_for(endpoint, wall));
    let (heard, waiting) = client.liveness();
    if !waiting {
        app.reconnect.waiting_since = None;
    } else if app.reconnect.waiting_since.is_none() {
        app.reconnect.waiting_since = Some(now);
    }
    let waiting_for = app
        .reconnect
        .waiting_since
        .map(|since| now.saturating_duration_since(since.max(heard)));
    let heard_ago = now.saturating_duration_since(heard);
    match health(heard_ago, waiting_for, untouched, stuck_after) {
        Health::Stuck => {
            tracing::debug!(
                heard_s = heard_ago.as_secs(),
                untouched_s = untouched.unwrap_or_default().as_secs(),
                "the shared app server stopped answering and touching its endpoint"
            );
            if let Some(waited) = waiting_for.filter(|waited| *waited >= NOT_RESPONDING_AFTER) {
                show(app, waited);
            }
            Checked::Stuck
        }
        Health::Silent(waited) => {
            show(app, waited);
            Checked::Redraw
        }
        Health::Answering if clear(app) => Checked::Redraw,
        Health::Answering => Checked::Unchanged,
    }
}

/// Check the connection now: `None` when nothing changed, else the reconnect a stuck server
/// started, if any.
pub async fn tick(
    app: &mut App,
    client: &Client,
    launch: &Launch,
    lost: super::Lost<'_>,
) -> Option<Option<Running>> {
    let stuck_after = heartbeat::stuck_after_here();
    match check(
        app,
        client,
        clock::real_now(),
        SystemTime::now(),
        stuck_after,
    ) {
        Checked::Stuck => Some(super::on_stuck(app, client, launch, lost).await),
        Checked::Redraw => Some(None),
        Checked::Unchanged => None,
    }
}

/// The row while a request goes unanswered.
pub fn silent_text(waited: Duration) -> String {
    format!(
        "The app server has not answered for {}s. It may be busy; Vibe reconnects only if it stops responding entirely.",
        waited.as_secs()
    )
}

fn show(app: &mut App, waited: Duration) {
    let revision = app.view.transcript.revision();
    let id = app
        .reconnect
        .silent_row
        .get_or_insert_with(|| format!("rs-server-silent-{revision}"))
        .clone();
    local::add_command_warning(&mut app.view.transcript, &id, &silent_text(waited));
}

/// Remove the not-answering row; whether one showed.
pub fn clear(app: &mut App) -> bool {
    let Some(id) = app.reconnect.silent_row.take() else {
        return false;
    };
    app.view.transcript.remove(&id);
    true
}
