//! Replay drain sentinels release the e2e fence ack per request.

use serde_json::json;
use vibe_rs::app::Status;
use vibe_rs::server::notification;
use vibe_rs::telemetry::{self, TelemetryEvent};

use crate::support::wired::Wired;

#[tokio::test]
async fn a_request_owes_frames_until_its_drain_sentinel_lands() {
    let mut wired = Wired::with_status(Status::Starting);
    let client = wired.client.clone();
    assert!(!client.owes_replay_frames());

    client.request("first", json!({})).await.expect("first");
    client.request("second", json!({})).await.expect("second");
    assert!(client.owes_replay_frames());

    wired.notify(notification::REPLAY_DRAINED, json!({"requestId": 1}));
    assert!(client.owes_replay_frames());
    wired.notify(notification::REPLAY_DRAINED, json!({"requestId": 2}));
    assert!(!client.owes_replay_frames());
}

fn event() -> TelemetryEvent {
    TelemetryEvent {
        name: "vibe.test",
        properties: Default::default(),
    }
}

#[tokio::test]
async fn sent_telemetry_owes_frames_until_its_drain_sentinel_lands() {
    let mut wired = Wired::ready();

    telemetry::send(&wired.client, "session", event());
    wired.next_frame().await;
    assert!(wired.client.owes_replay_frames());

    wired.client.mark_replay_drained(1);
    assert!(!wired.client.owes_replay_frames());
}
