//! Approval options follow the server's offered choices and grant scope.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::Status;
use vibe_rs::approval::{self, ApprovalOption};
use vibe_rs::server::{ApprovalCallback, ApprovalDecisionType, ApprovalDetail};

use crate::support::{key, stub, with_status};

fn options(detail: Value) -> Vec<ApprovalOption> {
    let detail: ApprovalDetail = serde_json::from_value(detail).unwrap();
    approval::options(&detail)
}

fn labels(detail: Value) -> Vec<String> {
    options(detail).into_iter().map(|o| o.label).collect()
}

#[test]
fn only_offered_choices_are_listed_in_order() {
    let offered = options(json!({"choices": ["deny", "cancel_turn", "approve"]}));
    let decisions: Vec<_> = offered.iter().map(|o| o.decision).collect();
    assert_eq!(
        decisions,
        [ApprovalDecisionType::Approve, ApprovalDecisionType::Deny]
    );
    assert_eq!(offered[0].label, "Allow once");
    assert_eq!(offered[1].label, "Deny");
}

#[test]
fn unknown_choices_are_ignored() {
    assert_eq!(
        labels(json!({"choices": ["approve", "switch_to_smart_approve", "deny"]})),
        ["Allow once", "Deny"]
    );
}

#[test]
fn an_older_server_without_choices_offers_every_answer() {
    assert_eq!(
        labels(json!({})),
        [
            "Allow once",
            "Allow for remainder of this session",
            "Always allow",
            "Deny",
        ]
    );
}

#[test]
fn each_remembering_answer_shows_its_own_scopes() {
    assert_eq!(
        labels(json!({"grantScopes": {
            "approve_for_session": [{"kind": "reads_under", "subject": "~/notes"}],
            "approve_permanently": [{"kind": "path", "subject": "~/notes/a.md"}],
        }})),
        [
            "Allow once",
            "Allow for remainder of this session (reading files under ~/notes)",
            "Always allow (~/notes/a.md)",
            "Deny",
        ]
    );
}

#[test]
fn every_scope_kind_is_worded_and_joined() {
    let scopes = json!([
        {"kind": "paths_under", "subject": "~/notes"},
        {"kind": "command_prefix", "subject": "grep"},
        {"kind": "exact_command", "subject": null},
        {"kind": "exact_call", "subject": "~/.vibe/skills/x/SKILL.md"},
        {"kind": "workspace_edits"},
        {"kind": "tool", "subject": "Create issue"},
        {"kind": "permission", "subject": "Network access"},
        {"kind": "future_kind", "subject": "something"},
        {"kind": "future_kind"},
    ]);
    assert_eq!(
        labels(json!({"grantScopes": {"approve_for_session": scopes}}))[1],
        "Allow for remainder of this session (files under ~/notes, \
         commands starting with \"grep\", \
         this exact command, this exact change to ~/.vibe/skills/x/SKILL.md, \
         edits inside this workspace, every Create issue call, \
         Network access, something)"
    );
}

#[test]
fn a_remembering_answer_without_scopes_keeps_its_plain_label() {
    let labels = labels(json!({"grantScopes": {"approve_for_session": []}}));
    assert_eq!(labels[1], "Allow for remainder of this session");
    assert_eq!(labels[2], "Always allow");
}

#[test]
fn web_search_tool_grant_reads_naturally() {
    assert_eq!(
        labels(json!({"grantScopes": {
            "approve_for_session": [{"kind": "tool", "subject": "web search"}],
            "approve_permanently": [{"kind": "tool", "subject": "web search"}],
        }})),
        [
            "Allow once",
            "Allow for remainder of this session (every web search call)",
            "Always allow (every web search call)",
            "Deny",
        ]
    );
}

#[tokio::test]
async fn navigation_wraps_over_the_offered_options_only() {
    let mut app = with_status(Status::Ready);
    let callback: ApprovalCallback = serde_json::from_value(json!({
        "callbackId": "approval-1",
        "sessionId": "session-1",
        "detail": {"kind": "approval", "choices": ["approve", "deny", "cancel_turn"]},
    }))
    .unwrap();
    app.approval.enqueue(callback).unwrap();
    approval::show_pending(&mut app);
    app.approval.mount_time = None;

    approval::handle_key(&mut app, &stub(), key(KeyCode::Up));
    assert_eq!(app.approval.list.selected(), 1, "Up wraps to Deny");
    approval::handle_key(&mut app, &stub(), key(KeyCode::Char('3')));
    assert!(
        app.approval.active.is_some(),
        "out-of-range digit is ignored"
    );
}
