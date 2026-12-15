//! A dismissed PR/MR leaves the rail and the PR window, live or on the next read.

use serde_json::json;

use vibe_rs::artifacts;
use vibe_rs::artifacts_modal;

use crate::artifacts_actions::{app_with, pr};
use crate::support::{notify, stub};

const SESSION: &str = "00000000-0000-4000-8000-000000000001";

fn keys(app: &vibe_rs::app::App) -> Vec<&str> {
    app.session
        .artifacts
        .iter()
        .map(|artifact| artifact.external_key.as_str())
        .collect()
}

#[tokio::test]
async fn a_dismissed_pr_leaves_the_list() {
    let mut app = app_with(vec![pr(1, 10, json!({})), pr(2, 11, json!({}))]);
    let dismissed = json!({
        "id": "a2",
        "sessionId": SESSION,
        "kind": "pull_request",
        "provider": "github",
        "externalKey": "github.com/o/r/pull/2",
        "externalUrl": "https://github.com/o/r/pull/2",
        "discoveredAt": "2026-10-18T11:00:00+00:00",
    });
    notify(
        &mut app,
        "artifacts/dismissed",
        json!({ "sessionId": SESSION, "artifact": dismissed }),
    );
    assert_eq!(keys(&app), ["github.com/o/r/pull/1"]);
}

#[tokio::test]
async fn the_window_keeps_its_highlight_and_closes_once_empty() {
    let mut app = app_with(vec![pr(1, 10, json!({})), pr(2, 11, json!({}))]);
    artifacts_modal::open(&mut app, &stub());
    artifacts_modal::navigate(&mut app, true);
    artifacts::remove(&mut app, &pr(2, 11, json!({})));
    let selected = artifacts_modal::selected(&app).expect("selected");
    assert_eq!(selected.external_key, "github.com/o/r/pull/1");
    artifacts::remove(&mut app, &pr(1, 10, json!({})));
    assert!(!artifacts_modal::is_open(&app));
}

#[test]
fn a_read_drops_what_the_session_no_longer_lists() {
    let mut app = app_with(vec![pr(1, 10, json!({})), pr(2, 11, json!({}))]);
    artifacts::apply_list(&mut app, SESSION, vec![pr(1, 10, json!({}))]);
    assert_eq!(keys(&app), ["github.com/o/r/pull/1"]);
}

#[tokio::test]
async fn a_read_with_only_new_prs_keeps_the_window_open() {
    let mut app = app_with(vec![pr(1, 10, json!({}))]);
    artifacts_modal::open(&mut app, &stub());
    artifacts::apply_list(&mut app, SESSION, vec![pr(2, 11, json!({}))]);
    assert_eq!(keys(&app), ["github.com/o/r/pull/2"]);
    assert!(artifacts_modal::is_open(&app));
}
