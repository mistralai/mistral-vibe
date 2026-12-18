//! Replay-server drain tracking, so the e2e fence ack never beats owed frames.

use std::sync::atomic::Ordering;

use anyhow::{anyhow, Result};
use serde_json::Value;
use tokio::sync::oneshot;

use super::{Client, Request, RequestFailure};

impl Client {
    /// Record the replay server's `replay/drained` sentinel for request `id`.
    pub fn mark_replay_drained(&self, id: u64) {
        self.replay_drained.fetch_max(id, Ordering::Relaxed);
    }

    /// Whether a request this client sent still has frames on the way (replay only).
    pub fn owes_replay_frames(&self) -> bool {
        self.replay_drained.load(Ordering::Relaxed) + 1 < self.next_id.load(Ordering::Relaxed)
    }

    /// Enqueue a long-lived request without holding the client busy until its reply arrives.
    pub fn send_now_tracked(
        &self,
        method: &str,
        params: Value,
    ) -> Result<oneshot::Receiver<(Result<Value, RequestFailure>, crate::work::Work)>> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let rx = self.pending.register_tracked(id);
        let frame = match serde_json::to_string(&Request::call(id, method, params)) {
            Ok(frame) => frame,
            Err(err) => {
                self.pending.remove(id);
                return Err(err.into());
            }
        };
        if self.to_writer.send(Some(frame)).is_err() {
            self.pending.remove(id);
            return Err(anyhow!("writer task gone"));
        }
        Ok(rx)
    }
}
