//! Outside-workspace fail-closed UX, terminal sizing, pinned header scroll, and resize mouse cancellation.

use std::time::Duration;

use crossterm::event::KeyCode;
use ratatui::layout::Rect;
use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::approval;
use vibe_rs::server::{ApprovalDecisionType, ApprovalDetail, CallbackOutput};

use super::approval_outside_scope::{open_callback, outside_write, render_approval};
use crate::support::wired::Wired;
use crate::support::{down, key, up};

fn wired_with(id: &str, detail: Value) -> Wired {
    let mut wired = Wired::ready();
    wired.app.set_status(Status::Ready);
    open_callback(&mut wired.app, id, detail);
    wired
}

fn wired_outside(id: &str) -> Wired {
    wired_with(
        id,
        outside_write(Some(json!("/var/tmp/outside/note.txt")), "hello\n"),
    )
}

fn active_decisions(app: &App) -> Vec<ApprovalDecisionType> {
    approval::active_options(app)
        .iter()
        .map(|o| o.decision)
        .collect()
}

fn press_key(wired: &mut Wired, code: KeyCode) {
    approval::handle_key(&mut wired.app, &wired.client, key(code));
}

fn press_row(wired: &mut Wired, row: Rect) {
    approval::handle_mouse(&mut wired.app, &wired.client, down(row.x + 1, row.y));
}

fn release_row(wired: &mut Wired, row: Rect) {
    approval::handle_mouse(&mut wired.app, &wired.client, up(row.x + 1, row.y));
}

fn row_zero(wired: &Wired) -> Rect {
    wired.app.approval.list.rows_of(0).next().expect("row 0")
}

async fn recv_decision(wired: &mut Wired) -> Value {
    let req = tokio::time::timeout(Duration::from_millis(200), wired.frames.recv())
        .await
        .expect("expected approval callback/result")
        .expect("request payload");
    assert_eq!(req["method"], "callback/result");
    req["params"]["result"]["output"]["decision"].clone()
}

async fn assert_no_frame(wired: &mut Wired, msg: &str) {
    assert!(
        tokio::time::timeout(Duration::from_millis(50), wired.frames.recv())
            .await
            .is_err(),
        "{msg}"
    );
}

#[tokio::test]
async fn outside_scope_missing_null_or_empty_resolved_path_disables_allow_once() {
    for (label, resolved) in [
        ("missing", None),
        ("null", Some(Value::Null)),
        ("empty", Some(json!(""))),
    ] {
        let detail_json = outside_write(resolved, "hello\n");
        let detail: ApprovalDetail = serde_json::from_value(detail_json.clone()).unwrap();
        assert_eq!(detail.resolved_path(), None, "case={label}");
        let offered: Vec<_> = approval::options(&detail)
            .iter()
            .map(|o| o.decision)
            .collect();
        assert_eq!(offered, [ApprovalDecisionType::Deny], "case={label}");
        let out = serde_json::to_value(CallbackOutput::approval_for(
            &detail,
            ApprovalDecisionType::Approve,
        ))
        .unwrap();
        assert!(out["decision"].get("allowOutsideDefaultScope").is_none());

        let mut wired = wired_with(&format!("approval-missing-{label}"), detail_json);
        let screen = render_approval(&mut wired.app, 100, 24);
        assert!(!screen.contains("Allow once"), "case={label}:\n{screen}");
        assert!(screen.contains("resolved path missing"), "case={label}");
        assert!(screen.contains("Deny"), "case={label}");
        assert_eq!(active_decisions(&wired.app), [ApprovalDecisionType::Deny]);

        press_key(&mut wired, KeyCode::Char('y'));
        assert_no_frame(&mut wired, "'y' must not authorize Approve").await;

        press_key(&mut wired, KeyCode::Enter);
        let answer = recv_decision(&mut wired).await;
        assert_eq!(answer["type"], "deny", "case={label}");
        assert!(answer.get("allowOutsideDefaultScope").is_none());
    }
}

#[tokio::test]
async fn short_terminal_disables_outside_scope_approval_until_notice_and_path_fit() {
    let mut wired = wired_outside("approval-short");

    // Height 10 -> detail_capacity == 0; height 13 -> only warning fits, resolved path hidden.
    for height in [10, 13] {
        let screen = render_approval(&mut wired.app, 100, height);
        assert!(
            !screen.contains("Allow once"),
            "Allow once offered at height {height}:\n{screen}"
        );
        assert!(screen.contains("Deny"));
        assert_eq!(active_decisions(&wired.app), [ApprovalDecisionType::Deny]);

        press_key(&mut wired, KeyCode::Char('y'));
        assert_no_frame(&mut wired, "'y' must not approve on short terminal").await;
    }

    // Growing short -> tall restores Allow once while keeping Deny selected.
    let tall = render_approval(&mut wired.app, 100, 24);
    assert!(tall.contains("Outside workspace (one-time approval only)"));
    assert!(tall.contains("Resolved path: /var/tmp/outside/note.txt"));
    assert!(tall.contains("1. Allow once"));
    assert_eq!(wired.app.approval.list.selected(), 1);
    assert_eq!(
        active_decisions(&wired.app),
        [ApprovalDecisionType::Approve, ApprovalDecisionType::Deny]
    );

    // Shrink while Deny is highlighted, grow back, and verify Enter still submits Deny.
    let _ = render_approval(&mut wired.app, 100, 10);
    assert_eq!(wired.app.approval.list.selected(), 0);
    let regrown = render_approval(&mut wired.app, 100, 24);
    assert!(regrown.contains("1. Allow once"));
    assert_eq!(wired.app.approval.list.selected(), 1);
    press_key(&mut wired, KeyCode::Enter);
    let answer = recv_decision(&mut wired).await;
    assert_eq!(answer["type"], "deny");
    assert!(answer.get("allowOutsideDefaultScope").is_none());
}

#[tokio::test]
async fn outside_scope_header_stays_pinned_while_scrolling_long_detail() {
    let long_content = (1..=60)
        .map(|n| format!("line-{n:02}"))
        .collect::<Vec<_>>()
        .join("\n");
    let mut wired = wired_with(
        "approval-scroll",
        outside_write(Some(json!("/var/tmp/outside/long.txt")), &long_content),
    );

    let short = render_approval(&mut wired.app, 100, 10);
    assert!(!short.contains("Allow once"));

    let before = render_approval(&mut wired.app, 100, 24);
    assert!(before.contains("Outside workspace (one-time approval only)"));
    assert!(before.contains("Resolved path: /var/tmp/outside/long.txt"));
    assert!(before.contains("line-01"));

    press_key(&mut wired, KeyCode::PageDown);
    press_key(&mut wired, KeyCode::PageDown);
    assert!(wired.app.approval.detail_scroll > 0);

    let after = render_approval(&mut wired.app, 100, 24);
    assert!(!after.contains("line-01"), "detail did not scroll");
    assert!(after.contains("Outside workspace (one-time approval only)"));
    assert!(after.contains("Resolved path: /var/tmp/outside/long.txt"));
}

#[tokio::test]
async fn first_outside_prompt_denies_on_enter_and_accepts_explicit_allow_once() {
    for (key_code, decision, outside_opt_in) in [
        (KeyCode::Enter, "deny", None),
        (KeyCode::Char('1'), "approve", Some(&json!(true))),
    ] {
        let mut wired = wired_outside("approval-first-render");
        render_approval(&mut wired.app, 100, 24);
        press_key(&mut wired, key_code);
        let answer = recv_decision(&mut wired).await;
        assert_eq!(answer["type"], decision);
        assert_eq!(answer.get("allowOutsideDefaultScope"), outside_opt_in);
    }
}

#[tokio::test]
async fn in_scope_height_four_keeps_deny_selection_and_sends_deny_on_enter() {
    let mut wired = wired_with(
        "approval-in-scope-short",
        json!({
            "effect": {
                "toolName": "write_file",
                "kind": "file_write",
                "input": {"filePath": "inside.txt", "content": "hello\n"}
            },
            "choices": ["approve", "approve_for_session", "approve_permanently", "deny"],
        }),
    );

    render_approval(&mut wired.app, 100, 24);
    press_key(&mut wired, KeyCode::Up);
    assert_eq!(wired.app.approval.list.selected(), 3);

    // Height 4 forces max_height == 2 (< 3); in-scope approval keeps all 4 choices and Deny.
    render_approval(&mut wired.app, 100, 4);
    assert_eq!(wired.app.approval.list.selected(), 3);
    assert_eq!(
        active_decisions(&wired.app),
        [
            ApprovalDecisionType::Approve,
            ApprovalDecisionType::ApproveForSession,
            ApprovalDecisionType::ApprovePermanently,
            ApprovalDecisionType::Deny,
        ]
    );

    press_key(&mut wired, KeyCode::Enter);
    let answer = recv_decision(&mut wired).await;
    assert_eq!(answer["type"], "deny");
}

#[tokio::test]
async fn compact_deny_press_is_cancelled_when_resize_restores_allow_once() {
    let mut wired = wired_outside("approval-press-resize");

    render_approval(&mut wired.app, 100, 10);
    let compact_deny = row_zero(&wired);
    press_row(&mut wired, compact_deny);

    // Grow terminal: Allow once returns at index 0, Deny moves to index 1.
    render_approval(&mut wired.app, 100, 24);
    assert_eq!(wired.app.approval.list.selected(), 1);
    let tall_allow = row_zero(&wired);
    release_row(&mut wired, tall_allow);

    assert_no_frame(&mut wired, "release after compact->tall must not approve").await;
    assert_eq!(wired.app.approval.list.selected(), 1);
}

#[tokio::test]
async fn tall_allow_once_press_is_cancelled_on_resize_event_before_redraw() {
    let mut wired = wired_outside("approval-resize-before-redraw");

    render_approval(&mut wired.app, 100, 24);
    let tall_allow = row_zero(&wired);
    press_row(&mut wired, tall_allow);

    // Resize event arrives and mouse-up follows before the next frame redraws.
    vibe_rs::event_loop::handle_resize(&mut wired.app, 40);
    release_row(&mut wired, tall_allow);

    assert_no_frame(&mut wired, "release after resize event must not approve").await;
    assert!(wired.app.approval.active.is_some());
}

#[tokio::test]
async fn tall_allow_once_press_is_cancelled_when_shrink_hides_notice() {
    let mut wired = wired_outside("approval-tall-to-compact");

    render_approval(&mut wired.app, 100, 24);
    let tall_allow = row_zero(&wired);
    press_row(&mut wired, tall_allow);

    // Shrink to compact height 10: Deny renders at index 0; release must not submit.
    render_approval(&mut wired.app, 100, 10);
    assert_eq!(active_decisions(&wired.app), [ApprovalDecisionType::Deny]);
    let compact_deny = row_zero(&wired);
    assert_ne!(compact_deny.y, tall_allow.y);
    release_row(&mut wired, compact_deny);
    assert_no_frame(&mut wired, "release on compact Deny must not submit").await;
    assert!(wired.app.approval.active.is_some());

    // Re-arm on tall, then shrink to height 4 where the box cannot draw and clears hits.
    render_approval(&mut wired.app, 100, 24);
    let tall_allow = row_zero(&wired);
    press_row(&mut wired, tall_allow);

    render_approval(&mut wired.app, 100, 4);
    assert!(wired.app.approval.list.rows_of(0).next().is_none());
    assert_eq!(active_decisions(&wired.app), [ApprovalDecisionType::Deny]);
    release_row(&mut wired, tall_allow);
    assert_no_frame(
        &mut wired,
        "release at old hitbox after height<=4 must not submit",
    )
    .await;
    assert!(wired.app.approval.active.is_some());
}
