//! Session-artifact labels, latest-first list, count label and the artifacts modal's highlight state.

use serde_json::{json, Value};

use vibe_rs::app::App;
use vibe_rs::artifacts;
use vibe_rs::artifacts_modal;
use vibe_rs::server::PublicSessionArtifact;

const URL: &str = "https://github.com/mistral-ai/vibe/pull/123";
const T1: &str = "2026-10-18T10:00:00+00:00";
const T2: &str = "2026-10-18T11:00:00+00:00";
const SESSION: &str = "00000000-0000-4000-8000-000000000001";

fn artifact(
    id: &str,
    provider: &str,
    details: Value,
    discovered_at: &str,
) -> PublicSessionArtifact {
    serde_json::from_value(json!({
        "id": id,
        "sessionId": "00000000-0000-4000-8000-000000000001",
        "kind": "pull_request",
        "provider": provider,
        "externalKey": format!("github.com/mistral-ai/vibe/pull/{id}"),
        "externalUrl": URL,
        "displayTitle": "Fix the thing",
        "discoveredAt": discovered_at,
        "viewedAt": null,
        "details": details,
    }))
    .expect("artifact")
}

fn github(id: &str, number: u64, discovered_at: &str) -> PublicSessionArtifact {
    artifact(
        id,
        "github",
        json!({ "pullRequestNumber": number }),
        discovered_at,
    )
}

fn gitlab(id: &str, iid: u64, discovered_at: &str) -> PublicSessionArtifact {
    artifact(
        id,
        "gitlab",
        json!({ "mergeRequestIid": iid }),
        discovered_at,
    )
}

#[test]
fn label_uses_the_forge_number() {
    for (case, artifact, want) in [
        ("github PR number", github("a1", 123, T1), "PR #123"),
        ("gitlab MR iid", gitlab("a1", 7, T1), "MR !7"),
    ] {
        assert_eq!(artifacts::label(&artifact), want, "{case}");
    }
}

#[test]
fn label_falls_back_to_the_kind_without_a_number() {
    let no_details = artifact("a1", "github", Value::Null, T1);
    assert_eq!(artifacts::label(&no_details), "PR");
    let empty = artifact("a2", "gitlab", json!({}), T1);
    assert_eq!(artifacts::label(&empty), "MR");
}

#[test]
fn upsert_keeps_the_list_latest_first() {
    let mut app = App::default();
    artifacts::upsert(&mut app, github("a1", 1, T1));
    artifacts::upsert(&mut app, github("a2", 2, T2));
    assert_eq!(app.session.artifacts.len(), 2);
    let latest = artifacts::latest(&app).expect("artifact");
    assert_eq!(artifacts::label(latest), "PR #2");
    // An older notification arriving late joins the list without displacing
    // the latest.
    artifacts::upsert(&mut app, github("a3", 3, "2026-10-18T09:00:00+00:00"));
    assert_eq!(app.session.artifacts.len(), 3);
    let latest = artifacts::latest(&app).expect("artifact");
    assert_eq!(artifacts::label(latest), "PR #2");
    assert_eq!(artifacts::label(&app.session.artifacts[2]), "PR #3");
}

#[test]
fn upsert_replaces_an_updated_artifact_by_id() {
    let mut app = App::default();
    artifacts::upsert(&mut app, github("a1", 1, T1));
    let mut updated = github("a1", 1, "2026-10-18T12:00:00+00:00");
    updated.display_title = Some("Renamed".into());
    artifacts::upsert(&mut app, updated);
    assert_eq!(app.session.artifacts.len(), 1);
    assert_eq!(
        app.session.artifacts[0].display_title.as_deref(),
        Some("Renamed")
    );
}

#[test]
fn apply_list_keeps_every_artifact_latest_first() {
    let mut app = App::default();
    app.session.session_id = Some(SESSION.into());
    artifacts::apply_list(
        &mut app,
        SESSION,
        vec![github("a1", 1, T1), github("a2", 2, T2)],
    );
    assert_eq!(app.session.artifacts.len(), 2);
    let latest = artifacts::latest(&app).expect("artifact");
    assert_eq!(artifacts::label(latest), "PR #2");
}

#[test]
fn kinds_names_the_providers() {
    let prs = vec![github("a1", 1, T1), github("a2", 2, T2)];
    assert_eq!(artifacts::kinds(&prs), "PRs");
    let mrs = vec![gitlab("a3", 7, T1), gitlab("a4", 8, T2)];
    assert_eq!(artifacts::kinds(&mrs), "MRs");
    let mixed = vec![github("a1", 1, T1), gitlab("a3", 7, T2)];
    assert_eq!(artifacts::kinds(&mixed), "PRs/MRs");
}

#[test]
fn modal_title_names_the_providers_present() {
    let prs = vec![github("a1", 1, T1)];
    assert_eq!(artifacts::modal_title(&prs), "Pull Requests");
    let mrs = vec![gitlab("a3", 7, T1)];
    assert_eq!(artifacts::modal_title(&mrs), "Merge Requests");
    let mixed = vec![github("a1", 1, T1), gitlab("a3", 7, T2)];
    assert_eq!(
        artifacts::modal_title(&mixed),
        "Pull Requests / Merge Requests"
    );
    assert_eq!(artifacts::modal_title(&[]), "Artifacts");
}

#[tokio::test]
async fn the_modal_opens_on_the_latest_and_navigates_wrapping() {
    let mut app = App::default();
    app.session.session_id = Some(SESSION.into());
    app.artifacts_modal.enabled = true;
    artifacts::apply_list(
        &mut app,
        SESSION,
        vec![github("a1", 1, T1), github("a2", 2, T2)],
    );
    artifacts_modal::open(&mut app, &crate::support::stub());
    assert!(artifacts_modal::is_open(&app));
    let selected = artifacts_modal::selected(&app).expect("selected");
    assert_eq!(artifacts::label(selected), "PR #2");
    artifacts_modal::navigate(&mut app, true);
    let selected = artifacts_modal::selected(&app).expect("selected");
    assert_eq!(artifacts::label(selected), "PR #1");
    // Past the end it wraps back to the latest.
    artifacts_modal::navigate(&mut app, true);
    let selected = artifacts_modal::selected(&app).expect("selected");
    assert_eq!(artifacts::label(selected), "PR #2");
    artifacts_modal::close(&mut app);
    assert!(!artifacts_modal::is_open(&app));
}

// --- Phase 4: synced status and CI checks ---

fn details_with(extra: Value) -> Value {
    let mut details = json!({ "pullRequestNumber": 123 });
    let obj = details.as_object_mut().expect("object");
    if let Value::Object(extra) = extra {
        for (key, value) in extra {
            obj.insert(key, value);
        }
    }
    details
}

#[test]
fn the_status_label_reflects_the_lifecycle_state() {
    for (state, expected) in [
        ("merged", "merged"),
        ("closed", "closed"),
        ("draft", "draft"),
    ] {
        let artifact = artifact("a1", "github", details_with(json!({ "state": state })), T1);
        assert_eq!(
            artifacts::status_label(&artifact),
            Some(expected.to_owned()),
            "state {state}"
        );
    }
}

#[test]
fn the_status_label_reflects_the_synced_actionability_status() {
    for (pr_status, expected) in [
        ("action_needed", "action needed"),
        ("waiting", "waiting"),
        ("mergeable", "mergeable"),
    ] {
        let artifact = artifact(
            "a1",
            "github",
            details_with(json!({ "state": "open", "prStatus": pr_status })),
            T1,
        );
        assert_eq!(
            artifacts::status_label(&artifact),
            Some(expected.to_owned()),
            "prStatus {pr_status}"
        );
    }
}

#[test]
fn an_open_pr_without_a_synced_status_shows_none() {
    let artifact = artifact("a1", "github", details_with(json!({ "state": "open" })), T1);
    assert_eq!(artifacts::status_label(&artifact), None);
    assert_eq!(artifacts::labeled(&artifact), "PR #123");
}

#[test]
fn the_short_label_is_the_bare_number_and_falls_back_to_the_label() {
    assert_eq!(artifacts::short_label(&github("a1", 123, T1)), "#123");
    assert_eq!(artifacts::short_label(&gitlab("a2", 7, T1)), "!7");
    let bare = artifact("a3", "github", json!({}), T1);
    assert_eq!(artifacts::short_label(&bare), "PR");
}

#[test]
fn only_an_open_pr_flagged_action_needed_needs_action() {
    for (details, expected) in [
        (
            json!({ "state": "open", "prStatus": "action_needed" }),
            true,
        ),
        (
            json!({ "state": "reopened", "prStatus": "action_needed" }),
            true,
        ),
        (json!({ "prStatus": "action_needed" }), true),
        (
            json!({ "state": "merged", "prStatus": "action_needed" }),
            false,
        ),
        (
            json!({ "state": "closed", "prStatus": "action_needed" }),
            false,
        ),
        (
            json!({ "state": "draft", "prStatus": "action_needed" }),
            false,
        ),
        (
            json!({ "state": "open", "isInMergeQueue": true, "prStatus": "action_needed" }),
            false,
        ),
        (json!({ "state": "open", "prStatus": "waiting" }), false),
        (json!({ "state": "open" }), false),
    ] {
        let artifact = artifact("a1", "github", details_with(details.clone()), T1);
        assert_eq!(artifacts::needs_action(&artifact), expected, "{details}");
    }
}

#[test]
fn the_bar_label_carries_the_status() {
    let open = artifact(
        "a1",
        "github",
        details_with(json!({ "state": "open", "prStatus": "mergeable" })),
        T1,
    );
    assert_eq!(artifacts::labeled(&open), "PR #123 (mergeable)");

    let merged = artifact(
        "a2",
        "gitlab",
        details_with(json!({ "state": "merged", "mergeRequestIid": 7 })),
        T2,
    );
    assert_eq!(artifacts::labeled(&merged), "MR !7 (merged)");
}

#[test]
fn the_same_pr_under_another_id_replaces_it_instead_of_listing_it_twice() {
    let mut app = App::default();
    app.session.session_id = Some(SESSION.into());
    let mut first = github("a1", 72279, T1);
    first.external_key = "github.com/mistralai/dashboard/pull/72279".into();
    let mut again = github("a2", 72279, T2);
    again.external_key = first.external_key.clone();

    artifacts::apply_list(&mut app, SESSION, vec![first]);
    artifacts::upsert(&mut app, again);

    assert_eq!(app.session.artifacts.len(), 1);
    assert_eq!(app.session.artifacts[0].id, "a2");
}

#[test]
fn a_read_without_the_viewed_mark_keeps_the_pr_seen() {
    let mut app = App::default();
    let mut viewed = github("a1", 1, T1);
    viewed.viewed_at = Some(T2.into());
    artifacts::upsert(&mut app, viewed);

    artifacts::upsert(&mut app, github("a1", 1, T1));

    let stored = &app.session.artifacts[0];
    assert_eq!(stored.viewed_at.as_deref(), Some(T2));
    assert!(!artifacts::is_unseen(&app, stored));
}
