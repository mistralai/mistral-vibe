//! History paging against a scripted app-server.

use std::io::BufRead;
use std::sync::Arc;
use std::time::Duration;

use crate::common::self_exec::{reply, self_launch};
use serde_json::{json, Value};
use vibe_rs::headless_history::{read_history, HEADLESS_MAX_ENTRIES};
use vibe_rs::server::frames::MAX_FRAME;
use vibe_rs::server::Client;

const PAGE: usize = 500;
const TOTAL: usize = 1200;
/// The largest page the oversized fake server answers within `MAX_FRAME`.
const FITS: usize = 125;

#[test]
#[ignore]
fn fake_server_pages_history_backward() {
    serve_history(usize::MAX);
}

#[test]
#[ignore]
fn fake_server_answers_large_pages_oversized() {
    serve_history(FITS);
}

#[test]
#[ignore]
fn fake_server_answers_every_page_oversized() {
    serve_history(0);
}

/// Pages of up to `PAGE` entries; a page over `fits` entries is answered past `MAX_FRAME`.
fn serve_history(fits: usize) {
    for line in std::io::stdin().lock().lines() {
        let msg: Value = serde_json::from_str(&line.unwrap()).unwrap();
        if msg.get("id").is_none()
            || msg.get("method").and_then(Value::as_str) != Some("session/history/list")
        {
            continue;
        }
        let direction = msg
            .pointer("/params/page/direction")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let end = msg
            .pointer("/params/page/cursor")
            .and_then(Value::as_str)
            .map(|c| c.parse::<usize>().unwrap())
            .unwrap_or(TOTAL);
        let limit = msg
            .pointer("/params/page/limit")
            .and_then(Value::as_u64)
            .unwrap() as usize;
        if limit > fits {
            reply(
                &msg["id"],
                json!({"items": [], "pad": "x".repeat(MAX_FRAME)}),
            );
            continue;
        }
        let start = end.saturating_sub(PAGE.min(limit));
        let items: Vec<Value> = (start..end).map(|i| json!({"id": i.to_string()})).collect();
        // Mirror the server: the latest window has no after-cursor, so a forward walk stops after one page.
        let older_exist = start > 0 && direction == "backward";
        let next = older_exist.then(|| json!(start.to_string()));
        reply(&msg["id"], json!({"items": items, "nextCursor": next}));
    }
}

#[tokio::test]
async fn read_history_walks_all_pages_in_ascending_order() {
    let launch = self_launch(&test_name!("fake_server_pages_history_backward"));
    assert_full_history(launch).await;
}

#[tokio::test]
async fn read_history_halves_pages_too_large_for_a_frame() {
    let launch = self_launch(&test_name!("fake_server_answers_large_pages_oversized"));
    assert_full_history(launch).await;
}

#[tokio::test]
async fn read_history_fails_when_one_entry_is_too_large_for_a_frame() {
    let launch = self_launch(&test_name!("fake_server_answers_every_page_oversized"));
    let (client, _child, _notifications, _crash_rx) =
        Client::spawn(launch).await.expect("spawn backend");
    let client = Arc::new(client);

    let error = tokio::time::timeout(
        Duration::from_secs(30),
        read_history(&client, "session-1", HEADLESS_MAX_ENTRIES),
    )
    .await
    .expect("read_history timed out")
    .expect_err("read_history succeeded");

    assert!(format!("{error:#}").contains("app-server response too large"));
}

async fn assert_full_history(launch: vibe_rs::server::Launch) {
    let (client, _child, _notifications, _crash_rx) =
        Client::spawn(launch).await.expect("spawn backend");
    let client = Arc::new(client);

    let history = tokio::time::timeout(
        Duration::from_secs(10),
        read_history(&client, "session-1", HEADLESS_MAX_ENTRIES),
    )
    .await
    .expect("read_history timed out")
    .expect("read_history failed");

    let entries = history.as_array().expect("history array");
    assert_eq!(entries.len(), TOTAL);
    let ids: Vec<usize> = entries
        .iter()
        .map(|e| e["id"].as_str().unwrap().parse().unwrap())
        .collect();
    assert_eq!(ids.first(), Some(&0));
    assert_eq!(ids.last(), Some(&(TOTAL - 1)));
    assert!(ids.windows(2).all(|w| w[0] + 1 == w[1]));
}

#[tokio::test]
async fn read_history_refuses_a_history_over_its_cap() {
    let launch = self_launch(&test_name!("fake_server_pages_history_backward"));
    let (client, _child, _notifications, _crash_rx) =
        Client::spawn(launch).await.expect("spawn backend");
    let client = Arc::new(client);

    let error = tokio::time::timeout(
        Duration::from_secs(10),
        read_history(&client, "session-1", TOTAL - 1),
    )
    .await
    .expect("read_history timed out")
    .expect_err("read_history should refuse");

    assert_eq!(
        error.to_string(),
        format!("session history exceeds {} entries", TOTAL - 1)
    );
}
