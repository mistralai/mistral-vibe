//! Replace a running shared server that answers no hello and no longer touches its endpoint:
//! the new server retires it, once its own checks passed.

use std::time::Duration;

use super::super::endpoint::SharedEndpoint;
use super::super::heartbeat;
use super::Election;
use crate::clock;

pub(super) const REBIND_POLL: Duration = Duration::from_millis(100);

pub fn may_replace(election: &Election<'_>) -> bool {
    if clock::real_now() >= election.deadline {
        return false;
    }
    heartbeat::endpoint_is_stuck(election.address)
}

#[cfg(unix)]
pub fn socket_identity(address: &SharedEndpoint) -> Option<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    let SharedEndpoint::Socket(socket) = address else {
        return None;
    };
    let meta = std::fs::symlink_metadata(socket).ok()?;
    Some((meta.dev(), meta.ino()))
}

/// On Windows this returns `None`, so named pipes keep the old behaviour: no rebind detection,
/// and a CLI racing a replacement falls back to a private server.
#[cfg(not(unix))]
pub fn socket_identity(_address: &SharedEndpoint) -> Option<(u64, u64)> {
    None
}

pub fn rebound(dialled: Option<(u64, u64)>, address: &SharedEndpoint) -> bool {
    dialled.is_some_and(|dialled| socket_identity(address).is_some_and(|now| now != dialled))
}

pub async fn rebinding(dialled: Option<(u64, u64)>, address: &SharedEndpoint) {
    if dialled.is_none() {
        return std::future::pending().await;
    }
    while !rebound(dialled, address) {
        clock::sleep_real(REBIND_POLL).await;
    }
}

pub fn replace_after(replacing: bool) -> Option<Duration> {
    if !replacing {
        return None;
    }
    tracing::warn!(
        "the shared app server answers no hello and stopped touching its endpoint; starting a new one to replace it, its connected sessions stay"
    );
    Some(heartbeat::stuck_after_here())
}
