//! A shared server's heartbeat: each self-check touches its socket, so a socket untouched for
//! several self-checks belongs to a stuck server.

use std::time::{Duration, SystemTime};

use super::endpoint::SharedEndpoint;

pub const SELF_CHECK_INTERVAL: Duration = Duration::from_secs(30);
pub const SELF_CHECK_ENV: &str = "VIBE_SHARED_APP_SERVER_SELF_CHECK_MS";
pub const MISSED_SELF_CHECKS: u32 = 4;
pub const STUCK_AFTER: Duration =
    Duration::from_secs(SELF_CHECK_INTERVAL.as_secs() * MISSED_SELF_CHECKS as u64);

pub fn stuck_after(self_check_ms: Option<&str>) -> Duration {
    let interval = self_check_ms
        .and_then(|raw| raw.trim().parse::<u64>().ok())
        .map(Duration::from_millis)
        .unwrap_or(SELF_CHECK_INTERVAL)
        .max(SELF_CHECK_INTERVAL);
    interval.saturating_mul(MISSED_SELF_CHECKS)
}

pub fn stuck_after_here() -> Duration {
    stuck_after(std::env::var(SELF_CHECK_ENV).ok().as_deref())
}

pub fn is_stuck(untouched_for: Option<Duration>, threshold: Duration) -> bool {
    untouched_for.is_some_and(|age| age >= threshold)
}

pub fn untouched_for(address: &SharedEndpoint, now: SystemTime) -> Option<Duration> {
    let SharedEndpoint::Socket(socket) = address else {
        return None;
    };
    let touched = std::fs::symlink_metadata(socket).ok()?.modified().ok()?;
    now.duration_since(touched).ok()
}

pub fn endpoint_is_stuck(address: &SharedEndpoint) -> bool {
    is_stuck(
        untouched_for(address, SystemTime::now()),
        stuck_after_here(),
    )
}

#[cfg(all(test, unix))]
mod tests;
