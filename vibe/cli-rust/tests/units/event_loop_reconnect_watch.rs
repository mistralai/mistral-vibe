//! The health check of a shared-server connection: the row while a request goes unanswered, and
//! when a stuck server reconnects.

use std::time::{Duration, Instant, SystemTime};

use serde_json::json;
use tokio::io::AsyncWriteExt;
use vibe_rs::app::Status;
use vibe_rs::event_loop::reconnect;
use vibe_rs::event_loop::reconnect::watch::{check, silent_text, Checked};
use vibe_rs::server::Client;
use vibe_rs::shared_server::endpoint::SharedEndpoint;
use vibe_rs::shared_server::heartbeat::STUCK_AFTER;

use crate::event_loop_reconnect::{launch, saved_session, transcript_text, LEFT};

fn endpoint_file(name: &str) -> SharedEndpoint {
    let path = std::env::temp_dir().join(format!("vibe-reconnect-{name}-{}", std::process::id()));
    std::fs::write(&path, "").unwrap();
    SharedEndpoint::Socket(path)
}

#[tokio::test]
async fn an_unanswered_request_shows_a_row_and_only_a_stuck_server_reconnects() {
    let endpoint = endpoint_file("silent");
    let mut app = saved_session(Status::Ready, Some(endpoint.clone()));
    let (ours, _theirs) = tokio::io::duplex(1 << 16);
    let (client, _notifications, _crash) = Client::over_stream(ours);
    let wall = SystemTime::now();
    let t0 = Instant::now();
    assert_eq!(
        check(&mut app, &client, t0, wall, STUCK_AFTER),
        Checked::Unchanged
    );
    let _reply = client.send_now("session/compact", json!({})).unwrap();
    assert_eq!(
        check(&mut app, &client, t0, wall, STUCK_AFTER),
        Checked::Unchanged
    );
    let busy = Duration::from_secs(17);
    assert_eq!(
        check(&mut app, &client, t0 + busy, wall + busy, STUCK_AFTER),
        Checked::Redraw
    );
    let text = transcript_text(&mut app);
    assert!(text.contains(&silent_text(busy)), "{text}");
    let late = STUCK_AFTER + Duration::from_secs(5);
    assert_eq!(
        check(&mut app, &client, t0 + late, wall + late, STUCK_AFTER),
        Checked::Stuck
    );
    assert!(app.reconnect.silent_row.is_some());
    reconnect::begin(&mut app, 1, LEFT);
    assert!(
        app.reconnect.silent_row.is_none(),
        "the reconnect notice replaces it"
    );
    assert!(!transcript_text(&mut app).contains("has not answered"));
    let _ = std::fs::remove_file(endpoint.path());
}

#[tokio::test]
async fn a_stuck_server_under_an_unsaved_session_keeps_the_not_answered_row() {
    let endpoint = endpoint_file("unsaved");
    let mut app = saved_session(Status::Ready, Some(endpoint.clone()));
    app.session.session_persisted = false;
    let (ours, _theirs) = tokio::io::duplex(1 << 16);
    let (client, mut notifications, _crash) = Client::over_stream(ours);
    let _reply = client.send_now("session/compact", json!({})).unwrap();
    let (t0, wall) = (Instant::now(), SystemTime::now());
    check(&mut app, &client, t0, wall, STUCK_AFTER);
    let late = STUCK_AFTER + Duration::from_secs(5);
    for tick in 0..3 {
        let at = late + Duration::from_secs(tick);
        assert_eq!(
            check(&mut app, &client, t0 + at, wall + at, STUCK_AFTER),
            Checked::Stuck
        );
        let lost = reconnect::Lost {
            deferred: &mut None,
            notifications: &mut notifications,
        };
        let running = reconnect::on_stuck(&mut app, &client, &launch(), lost).await;
        assert!(running.is_none(), "nothing saved to resume");
        assert!(!app.server_closed);
        let text = transcript_text(&mut app);
        assert!(text.contains("has not answered"), "{text}");
    }
    let _ = std::fs::remove_file(endpoint.path());
}

#[tokio::test]
async fn a_session_still_starting_is_never_checked() {
    let endpoint = endpoint_file("starting");
    let mut app = saved_session(Status::Starting, Some(endpoint.clone()));
    let (ours, _theirs) = tokio::io::duplex(1 << 16);
    let (client, _notifications, _crash) = Client::over_stream(ours);
    let _reply = client.send_now("session/start", json!({})).unwrap();
    let (t0, wall) = (Instant::now(), SystemTime::now());
    let late = STUCK_AFTER * 2;
    check(&mut app, &client, t0, wall, STUCK_AFTER);
    assert_eq!(
        check(&mut app, &client, t0 + late, wall + late, STUCK_AFTER),
        Checked::Unchanged
    );
    let _ = std::fs::remove_file(endpoint.path());
}

#[tokio::test]
async fn a_server_that_answers_again_clears_the_row_and_a_touched_endpoint_is_not_stuck() {
    let endpoint = endpoint_file("answers");
    let mut app = saved_session(Status::Ready, Some(endpoint.clone()));
    let (ours, mut theirs) = tokio::io::duplex(1 << 16);
    let (client, _notifications, _crash) = Client::over_stream(ours);
    let wall = SystemTime::now();
    let t0 = Instant::now();
    let _reply = client.send_now("session/compact", json!({})).unwrap();
    check(&mut app, &client, t0, wall, STUCK_AFTER);
    let busy = Duration::from_secs(20);
    assert_eq!(
        check(&mut app, &client, t0 + busy, wall, STUCK_AFTER),
        Checked::Redraw
    );
    let late = STUCK_AFTER * 2;
    assert_eq!(
        check(&mut app, &client, t0 + late, wall, STUCK_AFTER),
        Checked::Redraw,
        "its endpoint is fresh: busy, not stuck"
    );
    theirs
        .write_all(b"{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}}\n")
        .await
        .unwrap();
    while client.liveness().1 {
        tokio::task::yield_now().await;
    }
    let (heard, _) = client.liveness();
    assert_eq!(
        check(&mut app, &client, heard, wall, STUCK_AFTER),
        Checked::Redraw
    );
    assert!(app.reconnect.silent_row.is_none());
    assert!(!transcript_text(&mut app).contains("has not answered"));
    let _ = std::fs::remove_file(endpoint.path());
}
