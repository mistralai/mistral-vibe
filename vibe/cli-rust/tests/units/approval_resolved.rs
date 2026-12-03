//! Server-side approval resolution, timeout dismissal, and snapshot reconciliation.

use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::approval;
use vibe_rs::server::{ApprovalCallback, RequestFailure, RpcError};

use crate::support::with_status;

fn approval_callback(callback_id: &str, session_id: &str, tool_name: &str) -> ApprovalCallback {
    serde_json::from_value(json!({
        "callbackId": callback_id,
        "sessionId": session_id,
        "detail": {
            "kind": "approval",
            "effect": {
                "toolName": tool_name,
            },
        },
    }))
    .unwrap()
}

fn transcript_text(app: &App) -> String {
    (0..app.view.transcript.entry_count())
        .filter_map(|index| app.view.transcript.entry(index))
        .filter_map(|entry| app.view.transcript.entry_raw(entry.id))
        .map(std::string::ToString::to_string)
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn expired_approval_dismisses_active_prompt_and_emits_notice() {
    let mut app = with_status(Status::Ready);
    app.approval
        .enqueue(approval_callback("cb-1", "session-1", "bash"))
        .unwrap();
    approval::show_pending(&mut app);
    assert!(app.approval.open);

    let entry = json!({
        "id": "cb-1",
        "type": "callback",
        "callbackId": "cb-1",
        "generationStatus": "completed",
        "detail": {
            "kind": "approval",
            "effect": {"toolName": "bash"},
        },
        "state": {
            "status": "expired",
            "reason": "Tool approval timed out after 5m: the user did not respond in time.",
        },
    });
    let params = json!({"entryId": "cb-1", "patch": []});

    approval::on_history_entry_updated(&mut app, Some(&entry), &params);

    assert!(!app.approval.open);
    assert!(app.approval.active.is_none());
    assert!(transcript_text(&app).contains("Approval timed out after 5m: bash was denied"));
}

#[test]
fn fast_fail_expired_approval_emits_concise_notice() {
    let mut app = with_status(Status::Ready);
    app.approval
        .enqueue(approval_callback("cb-fast", "session-1", "write_file"))
        .unwrap();
    approval::show_pending(&mut app);

    let entry = json!({
        "id": "cb-fast",
        "type": "callback",
        "callbackId": "cb-fast",
        "generationStatus": "completed",
        "detail": {"kind": "approval", "effect": {"toolName": "write_file"}},
        "state": {
            "status": "expired",
            "reason": "Tool approval timed out immediately: the previous 3 approval prompts went unanswered.",
        },
    });

    approval::on_history_entry_updated(&mut app, Some(&entry), &json!({"entryId": "cb-fast"}));

    assert!(!app.approval.open);
    assert!(transcript_text(&app).contains("Approval timed out: write_file was denied"));
}

#[test]
fn server_answered_approval_dismisses_without_timeout_notice_and_advances_queue() {
    let mut app = with_status(Status::Ready);
    app.approval
        .enqueue(approval_callback("cb-1", "session-1", "bash"))
        .unwrap();
    app.approval
        .enqueue(approval_callback("cb-2", "session-1", "edit"))
        .unwrap();
    approval::show_pending(&mut app);
    assert_eq!(
        app.approval.active.as_ref().unwrap().address.callback_id,
        "cb-1"
    );

    let entry = json!({
        "id": "cb-1",
        "type": "callback",
        "callbackId": "cb-1",
        "generationStatus": "completed",
        "detail": {"kind": "approval", "effect": {"toolName": "bash"}},
        "state": {"status": "answered", "output": {"type": "approval", "decision": {"type": "approve"}}},
    });
    approval::on_history_entry_updated(&mut app, Some(&entry), &json!({"entryId": "cb-1"}));

    assert!(app.approval.open);
    assert_eq!(
        app.approval.active.as_ref().unwrap().address.callback_id,
        "cb-2"
    );
    assert!(!transcript_text(&app).contains("Approval timed out"));
}

#[test]
fn snapshot_reconciliation_drops_stale_root_approvals_but_keeps_subagent_approvals() {
    let mut app = with_status(Status::Ready);
    app.approval
        .enqueue(approval_callback("cb-root", "root-1", "bash"))
        .unwrap();
    app.approval
        .enqueue(approval_callback("cb-child", "child-1", "bash"))
        .unwrap();
    approval::show_pending(&mut app);
    assert_eq!(
        app.approval.active.as_ref().unwrap().address.callback_id,
        "cb-root"
    );

    approval::reconcile_snapshot(&mut app, "root-1", &[]);

    assert!(app.approval.open);
    assert_eq!(
        app.approval.active.as_ref().unwrap().address.callback_id,
        "cb-child"
    );
}

#[test]
fn gone_event_clears_prompt_and_conflict_counts_as_callback_gone() {
    let mut app = with_status(Status::Ready);
    app.approval
        .enqueue(approval_callback("cb-1", "session-1", "bash"))
        .unwrap();
    approval::show_pending(&mut app);

    approval::apply_event(
        &mut app,
        approval::Event::Gone {
            callback_id: "cb-1".to_owned(),
        },
    );

    assert!(!app.approval.open);
    assert!(app.approval.active.is_none());

    let conflict = RequestFailure::Rpc(RpcError {
        code: json!("conflict"),
        message: "already answered".to_owned(),
        data: None,
    });
    assert!(conflict.is_callback_gone());
}

#[test]
fn gone_event_followed_by_expired_update_still_emits_timeout_notice_once() {
    let mut app = with_status(Status::Ready);
    app.approval
        .enqueue(approval_callback("cb-race", "session-1", "bash"))
        .unwrap();
    approval::show_pending(&mut app);

    approval::apply_event(
        &mut app,
        approval::Event::Gone {
            callback_id: "cb-race".to_owned(),
        },
    );
    assert!(!app.approval.open);

    let params = json!({
        "sessionId": "session-1",
        "entryId": "cb-race",
        "patch": [
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
            {"op": "replace", "path": "/state", "value": {"status": "expired", "reason": "Tool approval timed out after 5m: user did not respond."}},
        ],
    });
    approval::on_history_entry_updated(&mut app, None, &params);
    approval::on_history_entry_updated(&mut app, None, &params);

    let text = transcript_text(&app);
    assert_eq!(
        text.matches("Approval timed out after 5m: bash was denied")
            .count(),
        1
    );
}

#[test]
fn foreign_subagent_expired_update_dismisses_prompt_and_emits_notice() {
    use vibe_rs::event_handler;
    use vibe_rs::server::Notification;

    let mut app = with_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    app.session.session_id = Some("root-1".to_owned());
    app.approval
        .enqueue(approval_callback("cb-sub", "child-1", "bash"))
        .unwrap();
    approval::show_pending(&mut app);
    assert!(app.approval.open);

    let notification = Notification {
        method: "history/entryUpdated".to_owned(),
        params: json!({
            "sessionId": "child-1",
            "entryId": "cb-sub",
            "patch": [
                {"op": "replace", "path": "/generationStatus", "value": "completed"},
                {"op": "replace", "path": "/state", "value": {"status": "expired", "reason": "Tool approval timed out after 5m: no response."}},
            ],
        }),
    };

    event_handler::apply_notification(&mut app, &crate::support::stub(), &notification);

    assert!(!app.approval.open);
    assert!(app.approval.active.is_none());
    assert!(transcript_text(&app).contains("Approval timed out after 5m: bash was denied"));
}

#[test]
fn expiring_pending_only_approval_clears_action_required_loading_state() {
    let mut app = with_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    // Typing debounce keeps the approval in `pending` while `begin_action_required` is active.
    app.chat_input.last_keystroke = Some(vibe_rs::clock::now());
    app.approval
        .enqueue(approval_callback("cb-pend", "session-1", "bash"))
        .unwrap();
    approval::show_pending(&mut app);
    assert!(app.approval.active.is_none());
    assert!(app.approval.has_pending());
    assert_eq!(app.view.loading.label(), "Waiting for approval");

    let params = json!({
        "entryId": "cb-pend",
        "patch": [
            {"op": "replace", "path": "/generationStatus", "value": "completed"},
            {"op": "replace", "path": "/state", "value": {"status": "expired", "reason": "Tool approval timed out after 5m: no response."}},
        ],
    });
    approval::on_history_entry_updated(&mut app, None, &params);

    assert!(!app.approval.has_pending());
    assert_ne!(app.view.loading.label(), "Waiting for approval");
}
