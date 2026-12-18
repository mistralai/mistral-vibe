//! Outside-workspace file approvals: options, wire opt-in, path escaping, and preview skip.

use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::approval;
use vibe_rs::server::{ApprovalCallback, ApprovalDecisionType, ApprovalDetail, CallbackOutput};

use crate::support::{render, rows, with_status};

pub(super) fn render_approval(app: &mut App, width: u16, height: u16) -> String {
    rows(&render(width, height, |f| {
        vibe_rs::ui::approval::draw(app, f, f.area())
    }))
    .join("\n")
}

pub(super) fn outside_write(resolved_path: Option<Value>, content: &str) -> Value {
    let mut detail = json!({
        "effect": {
            "toolName": "write_file",
            "kind": "file_write",
            "input": {"filePath": "../outside/note.txt", "content": content}
        },
        "choices": ["approve", "deny", "cancel_turn"],
        "outsideDefaultScope": true,
    });
    if let Some(value) = resolved_path {
        detail["resolvedPath"] = value;
    }
    detail
}

pub(super) fn open_callback(app: &mut App, id: &str, detail: Value) {
    let callback: ApprovalCallback = serde_json::from_value(json!({
        "callbackId": id,
        "sessionId": "session-1",
        "detail": detail,
    }))
    .unwrap();
    app.approval.enqueue(callback).unwrap();
    approval::show_pending(app);
    app.approval.mount_time = None;
}

#[test]
fn outside_scope_offers_only_once_and_deny_and_ignores_grant_scopes() {
    let detail: ApprovalDetail = serde_json::from_value(json!({
        "outsideDefaultScope": true,
        "resolvedPath": "/tmp/outside/note.txt",
        "choices": ["approve", "approve_for_session", "approve_permanently", "deny"],
        "grantScopes": {
            "approve": [{"kind": "path", "subject": "/tmp/outside"}],
            "approve_for_session": [{"kind": "paths_under", "subject": "/tmp/outside"}],
        }
    }))
    .unwrap();
    let options = approval::options(&detail);
    let decisions: Vec<_> = options.iter().map(|o| o.decision).collect();
    let labels: Vec<_> = options.iter().map(|o| o.label.as_str()).collect();
    assert_eq!(
        decisions,
        [ApprovalDecisionType::Approve, ApprovalDecisionType::Deny]
    );
    assert_eq!(labels, ["Allow once", "Deny"]);

    let omitted: ApprovalDetail = serde_json::from_value(json!({
        "outsideDefaultScope": true,
        "resolvedPath": "/tmp/outside/note.txt",
    }))
    .unwrap();
    let decisions: Vec<_> = approval::options(&omitted)
        .iter()
        .map(|o| o.decision)
        .collect();
    assert_eq!(
        decisions,
        [ApprovalDecisionType::Approve, ApprovalDecisionType::Deny]
    );
}

#[test]
fn callback_output_sets_allow_outside_default_scope_only_for_explicit_once_outside() {
    let outside: ApprovalDetail = serde_json::from_value(json!({
        "outsideDefaultScope": true,
        "resolvedPath": "/tmp/outside/note.txt",
    }))
    .unwrap();
    let inside: ApprovalDetail = serde_json::from_value(json!({
        "outsideDefaultScope": false,
        "resolvedPath": "/work/note.txt",
    }))
    .unwrap();
    let legacy: ApprovalDetail = serde_json::from_value(json!({})).unwrap();

    let allow = serde_json::to_value(CallbackOutput::approval_for(
        &outside,
        ApprovalDecisionType::Approve,
    ))
    .unwrap();
    assert_eq!(allow["decision"]["type"], "approve");
    assert_eq!(allow["decision"]["allowOutsideDefaultScope"], true);

    for decision in [
        ApprovalDecisionType::Deny,
        ApprovalDecisionType::ApproveForSession,
        ApprovalDecisionType::ApprovePermanently,
    ] {
        let out = serde_json::to_value(CallbackOutput::approval_for(&outside, decision)).unwrap();
        assert!(out["decision"].get("allowOutsideDefaultScope").is_none());
    }
    for detail in [&inside, &legacy] {
        let out = serde_json::to_value(CallbackOutput::approval_for(
            detail,
            ApprovalDecisionType::Approve,
        ))
        .unwrap();
        assert_eq!(out["decision"]["type"], "approve");
        assert!(out["decision"].get("allowOutsideDefaultScope").is_none());
    }
    let headless = serde_json::to_value(CallbackOutput::denial("approval").unwrap()).unwrap();
    assert_eq!(headless["decision"]["type"], "deny");
    assert!(headless["decision"]
        .get("allowOutsideDefaultScope")
        .is_none());
}

#[test]
fn outside_scope_prompt_renders_resolved_path_without_adding_in_scope_noise() {
    let mut app = with_status(Status::Ready);
    open_callback(
        &mut app,
        "approval-out",
        outside_write(Some(json!("/tmp/outside/note.txt")), "hello\n"),
    );
    let screen = render_approval(&mut app, 100, 24);
    assert!(screen.contains("Outside workspace (one-time approval only)"));
    assert!(screen.contains("Resolved path: /tmp/outside/note.txt"));
    assert!(screen.contains("1. Allow once"));
    assert!(screen.contains("2. Deny"));
    assert!(!screen.contains("Allow for remainder"));
    assert!(!screen.contains("Always allow"));

    let mut inside_app = with_status(Status::Ready);
    open_callback(
        &mut inside_app,
        "approval-in",
        json!({
            "effect": {
                "toolName": "write_file",
                "kind": "file_write",
                "input": {"filePath": "note.txt", "content": "hello\n"}
            },
            "outsideDefaultScope": false,
            "resolvedPath": "/work/note.txt",
        }),
    );
    let inside_screen = render_approval(&mut inside_app, 100, 24);
    assert!(!inside_screen.contains("Outside workspace"));
    assert!(!inside_screen.contains("Resolved path:"));
}

#[tokio::test]
async fn outside_scope_file_edit_skips_pre_approval_disk_preview() {
    let dir = tempfile::tempdir().unwrap();
    let outside = dir.path().join("secret.txt");
    std::fs::write(&outside, "old line\n").unwrap();

    let mut app = with_status(Status::Ready);
    let (tx, mut rx) = mpsc::channel(4);
    app.events = Some(tx);
    open_callback(
        &mut app,
        "approval-edit-out",
        json!({
            "effect": {
                "toolName": "edit",
                "kind": "file_edit",
                "input": {
                    "filePath": outside.to_string_lossy(),
                    "oldString": "old line",
                    "newString": "new line",
                }
            },
            "choices": ["approve", "deny", "cancel_turn"],
            "outsideDefaultScope": true,
            "resolvedPath": outside.to_string_lossy(),
        }),
    );
    assert!(
        tokio::time::timeout(Duration::from_millis(100), rx.recv())
            .await
            .is_err(),
        "outside-workspace file_edit must not spawn a pre-approval disk preview"
    );
    assert!(app.approval.detail_preview.is_none());
}

#[test]
fn outside_scope_resolved_path_preserves_whitespace_verbatim_and_delimits_display() {
    for (raw, expected) in [
        (
            "/var/tmp/outside/note.txt ",
            Some("/var/tmp/outside/note.txt "),
        ),
        (
            " /var/tmp/outside/note.txt",
            Some(" /var/tmp/outside/note.txt"),
        ),
        ("", None),
    ] {
        let detail: ApprovalDetail = serde_json::from_value(json!({
            "outsideDefaultScope": true,
            "resolvedPath": raw,
        }))
        .unwrap();
        assert_eq!(detail.resolved_path(), expected);
    }

    for (id, raw_path, expected_line, forbidden) in [
        (
            "approval-space",
            "/var/tmp/outside/note.txt ",
            "Resolved path: \"/var/tmp/outside/note.txt \"",
            None,
        ),
        (
            "approval-bidi",
            "/var/tmp/outside/\u{202e}txt.exe",
            "Resolved path: \"/var/tmp/outside/\\u{202e}txt.exe\"",
            Some('\u{202e}'),
        ),
        (
            "approval-wj",
            "/var/tmp/outside/note\u{2060}.txt",
            "Resolved path: \"/var/tmp/outside/note\\u{2060}.txt\"",
            Some('\u{2060}'),
        ),
    ] {
        let mut app = with_status(Status::Ready);
        open_callback(
            &mut app,
            id,
            json!({
                "effect": {
                    "toolName": "read_file",
                    "kind": "file_read",
                    "input": {"filePath": "../outside/file"}
                },
                "choices": ["approve", "deny", "cancel_turn"],
                "outsideDefaultScope": true,
                "resolvedPath": raw_path,
            }),
        );
        let screen = render_approval(&mut app, 100, 24);
        assert!(
            screen.contains(expected_line),
            "id={id} expected {expected_line} in:\n{screen}"
        );
        if let Some(ch) = forbidden {
            assert!(!screen.contains(ch), "id={id} leaked raw control char");
        }
    }
}
