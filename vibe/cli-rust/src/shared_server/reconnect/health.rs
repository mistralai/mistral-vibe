//! A connected shared server's health: answering, silent for a while, or stuck by the same
//! criterion the election replaces it on (`heartbeat`).

use std::time::Duration;

use super::super::heartbeat;

/// A request unanswered this long shows that the server is not answering. Loaded servers stall
/// for several seconds, so it only informs; reconnecting waits for the stuck criterion.
pub const NOT_RESPONDING_AFTER: Duration = Duration::from_secs(15);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Health {
    Answering,
    /// A request has waited this long with no frame from the server.
    Silent(Duration),
    /// The server stopped touching its endpoint and sending frames for `stuck_after`.
    Stuck,
}

/// `heard_ago`: since the server's last frame. `waiting_for`: how long a request has waited
/// with no frame since, if one waits. `untouched`: since the server last touched its endpoint.
pub fn health(
    heard_ago: Duration,
    waiting_for: Option<Duration>,
    untouched: Option<Duration>,
    stuck_after: Duration,
) -> Health {
    if heartbeat::is_stuck(untouched, stuck_after) && heard_ago >= stuck_after {
        return Health::Stuck;
    }
    match waiting_for {
        Some(waited) if waited >= NOT_RESPONDING_AFTER => Health::Silent(waited),
        _ => Health::Answering,
    }
}
