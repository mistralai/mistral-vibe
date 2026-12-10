//! Replay-server drain tracking, so the e2e fence ack never beats owed frames.

use std::sync::atomic::Ordering;

use super::Client;

impl Client {
    /// Record the replay server's `replay/drained` sentinel for request `id`.
    pub fn mark_replay_drained(&self, id: u64) {
        self.replay_drained.fetch_max(id, Ordering::Relaxed);
    }

    /// Whether a request this client sent still has frames on the way (replay only).
    pub fn owes_replay_frames(&self) -> bool {
        self.replay_drained.load(Ordering::Relaxed) + 1 < self.next_id.load(Ordering::Relaxed)
    }
}
