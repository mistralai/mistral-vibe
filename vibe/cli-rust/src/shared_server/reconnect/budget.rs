//! How long one loss of the shared server may be spent reconnecting, across the crashes of one run.

use std::time::{Duration, Instant};

use super::Target;
use crate::app::Status;

/// A connection that stayed up this long earns a fresh window for its next loss.
pub const STABLE_AFTER: Duration = Duration::from_secs(60);
/// Past the replacement of a stuck server: the time to dial and resume on the new one.
const RESUME_SLACK: Duration = Duration::from_secs(30);
pub const ATTEMPT_LIMIT: Duration =
    Duration::from_secs(super::super::elect::SPAWN_DEADLINE.as_secs() + RESUME_SLACK.as_secs());

/// The reconnect window: long enough for a stuck server to be found stuck (`stuck_after`), a
/// replacement to win the election and start (`SPAWN_DEADLINE`), and the session to resume.
pub fn window(stuck_after: Duration) -> Duration {
    stuck_after + super::super::elect::SPAWN_DEADLINE + RESUME_SLACK
}

/// This CLI's reconnect bookkeeping, across the losses of one run.
#[derive(Default)]
pub struct Reconnect {
    pub target: Option<Target>,
    deadline: Option<Instant>,
    landed_at: Option<Instant>,
    spent: bool,
    /// What the session was doing when the server was lost, put back once reconnected.
    pub interrupted: Option<Status>,
    /// Since when a request has waited on the server, as the health check last saw it.
    pub waiting_since: Option<Instant>,
    /// The transcript row saying the server has not answered, while it shows.
    pub silent_row: Option<String>,
}

impl Reconnect {
    /// The deadline of the reconnect this loss starts, or continues when the last reconnect
    /// landed less than `STABLE_AFTER` ago; `None` once the window is spent, for good.
    pub fn deadline(&mut self, now: Instant, window: Duration) -> Option<Instant> {
        if self.spent {
            return None;
        }
        if self
            .landed_at
            .is_some_and(|at| now.saturating_duration_since(at) >= STABLE_AFTER)
        {
            self.deadline = None;
            self.landed_at = None;
        }
        let deadline = *self.deadline.get_or_insert(now + window);
        if now >= deadline {
            self.spent = true;
            return None;
        }
        Some(deadline)
    }

    /// A reconnect landed at `now`.
    pub fn landed(&mut self, now: Instant) {
        self.landed_at = Some(now);
    }

    /// No attempt landed in the window: later losses show the crash notice at once.
    pub fn exhausted(&mut self) {
        self.spent = true;
    }
}
