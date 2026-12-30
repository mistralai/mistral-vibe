//! Shell approval grouping respects path boundaries and server warnings.

use serde_json::{json, Value};
use vibe_rs::approval::ShellPermissions;
use vibe_rs::server::ApprovalDetail;

fn outside(path: &str) -> Value {
    json!({"scope": "outside_directory", "invocationPattern": path})
}

fn shell(permissions: Vec<Value>) -> ShellPermissions {
    let detail: ApprovalDetail = serde_json::from_value(json!({
        "effect": {"kind": "shell"}, "requiredPermissions": permissions
    }))
    .unwrap();
    ShellPermissions::new(&detail)
}

#[test]
fn only_more_than_three_unique_siblings_fold() {
    let root = if cfg!(windows) { "C:/tmp" } else { "/tmp" };
    let mut paths = ["a.png", "b.jpg", "c.png", "c.png", "sub/file.png"]
        .map(|name| outside(&format!("{root}/{name}")))
        .to_vec();
    let small = shell(paths.clone());
    assert!(small.groups.is_empty());
    assert_eq!(small.paths.len(), 4);
    paths.push(outside(&format!("{root}/d.txt")));
    let large = shell(paths);
    assert_eq!(large.groups.len(), 1);
    assert_eq!(large.groups[0].directory, root);
    assert_eq!(large.groups[0].files.len(), 4);
    assert!(!large.groups[0].images);
    assert_eq!(large.paths, [(format!("{root}/sub/file.png"), false)]);
}

#[test]
fn root_children_and_ambiguous_paths_never_fold() {
    let root = if cfg!(windows) { "C:/" } else { "/" };
    for (prefix, suffix) in [("", ""), ("tmp/./", ""), ("tmp/sub/../", ""), ("tmp/", "/")] {
        let paths = (0..4).map(|i| outside(&format!("{root}{prefix}{i}{suffix}")));
        let view = shell(paths.collect());
        assert!(view.groups.is_empty(), "{prefix}{suffix}");
        assert_eq!(view.paths.len(), 4);
    }
}

#[test]
fn sensitive_siblings_directories_and_patterns_stay_visible() {
    let root = if cfg!(windows) { "C:/tmp" } else { "/tmp" };
    let mut paths = ["a.png", "b.jpg", "c.PNG", "d.png", "secret", "*.png"]
        .map(|name| outside(&format!("{root}/{name}")))
        .to_vec();
    let directory = format!("{root}/unrelated");
    let sensitive = format!("{root}/secret");
    let flagged = format!("{root}/token");
    paths.push(json!({"scope":"outside_directory", "invocationPattern":flagged, "secret":true}));
    paths.push(json!({"scope":"file_pattern", "invocationPattern": sensitive}));
    paths.push(json!({"scope":"outside_directory", "invocationPattern": directory, "pathScopeRoot":directory}));
    paths.push(json!({"label":"legacy warning"}));
    paths.push(
        json!({"scope":"command_pattern", "secret":true, "label":"dynamic sensitive-file read"}),
    );
    let view = shell(paths);
    assert_eq!(
        view.labels,
        ["legacy warning", "dynamic sensitive-file read"]
    );
    assert_eq!(view.groups.len(), 1);
    assert!(view.groups[0].images);
    assert_eq!(view.groups[0].files.len(), 4);
    assert_eq!(view.paths[0], (sensitive, true));
    assert!(view.paths.contains(&(flagged, true)));
    assert!(view.paths.contains(&(directory, false)));
    assert!(view.paths.contains(&(format!("{root}/*.png"), false)));
}

#[tokio::test]
async fn toggling_paths_keeps_the_answer_and_only_records_expansion_state() {
    use crate::support::{key, stub, with_status};
    use crossterm::event::KeyCode;
    use vibe_rs::approval;
    let mut app = with_status(vibe_rs::app::Status::Ready);
    let (tx, mut events) = tokio::sync::mpsc::channel(2);
    app.telemetry_tx = Some(tx);
    let root = if cfg!(windows) { "C:/tmp" } else { "/tmp" };
    app.approval.shell = shell((0..4).map(|i| outside(&format!("{root}/{i}"))).collect());
    app.approval.review_visible = Some(false);
    approval::handle_key(&mut app, &stub(), key(KeyCode::Char('p')));
    assert!(events.try_recv().is_err());
    app.approval.review_visible = Some(true);
    app.approval.list.highlight(1);
    app.approval.detail_scroll = 12;
    for expanded in [true, false] {
        approval::handle_key(&mut app, &stub(), key(KeyCode::Char('p')));
        assert_eq!(app.approval.detail_scroll, 12);
        if expanded {
            app.approval.detail_scroll = 18;
        }
        assert_eq!(app.approval.list.selected(), 1);
        let event = events.try_recv().unwrap();
        assert_eq!(event.name, "vibe.approval_paths.toggled");
        assert_eq!(json!(event.properties), json!({"expanded": expanded}));
    }
}

#[tokio::test]
async fn shell_approval_needs_room_to_review_the_command() {
    use super::approval_outside_scope::{open_callback, render_approval};
    use crate::support::with_status;
    use vibe_rs::server::ApprovalDecisionType;
    let mut app = with_status(vibe_rs::app::Status::Ready);
    open_callback(
        &mut app,
        "shell",
        json!({
            "effect":{"kind":"shell", "input":{"command":"echo first\n".repeat(30)}},
            "requiredPermissions":[{"scope":"command_pattern", "secret":true, "label":"sensitive"}]
        }),
    );
    assert!(render_approval(&mut app, 50, 16).contains("Sensitive files ↓"));
    let small = render_approval(&mut app, 50, 9);
    assert!(small.contains("Enlarge terminal"));
    let options = vibe_rs::approval::active_options(&app);
    assert_eq!(options.len(), 1);
    assert_eq!(options[0].decision, ApprovalDecisionType::Deny);
    assert!(render_approval(&mut app, 50, 16).contains("echo first"));
    assert_eq!(app.approval.list.selected(), 3);
}

#[tokio::test]
async fn sensitive_approval_needs_both_the_warning_and_the_command() {
    use super::approval_outside_scope::{open_callback, render_approval};
    use crate::support::with_status;
    use vibe_rs::approval::active_options;

    let mut app = with_status(vibe_rs::app::Status::Ready);
    open_callback(
        &mut app,
        "shell",
        json!({
            "effect":{"kind":"shell", "input":{"command":"cat .env"}},
            "choices":["approve", "deny"],
            "requiredPermissions":[{"scope":"file_pattern", "secret":true, "label":"sensitive file"}]
        }),
    );
    let small = render_approval(&mut app, 50, 9);
    assert!(small.contains("Enlarge terminal"));
    assert!(!small.contains("Allow once"));
    assert_eq!(active_options(&app).len(), 1);
    let normal = render_approval(&mut app, 50, 12);
    assert!(normal.contains("cat .env"));
    assert!(normal.contains("sensitive file"));
    assert_eq!(active_options(&app).len(), 2);
    let narrow = render_approval(&mut app, 35, 12);
    assert!(narrow.contains("Sensitive files ↓"));
    assert!(narrow.contains("cat .env"));
    assert!(narrow.contains("Esc reject"));
}

#[tokio::test]
async fn shell_approval_accounts_for_the_goal_row() {
    use super::approval_outside_scope::{open_callback, render_approval};
    use crate::support::with_status;

    let mut app = with_status(vibe_rs::app::Status::Ready);
    open_callback(
        &mut app,
        "shell",
        json!({"effect":{"kind":"shell", "input":{"command":"echo ok"}}}),
    );
    assert!(render_approval(&mut app, 50, 13).contains("Allow once"));
    app.goal.goal = Some(
        serde_json::from_value(json!({
            "goalId":"goal-1", "revision":1, "objective":"Ship it", "status":"paused",
            "tokenBudget":50000, "tokensUsed":100, "timeUsedSeconds":10
        }))
        .unwrap(),
    );
    app.goal.resume_prompt = true;
    assert!(render_approval(&mut app, 50, 13).contains("Enlarge terminal"));
    assert_eq!(vibe_rs::approval::active_options(&app).len(), 1);
}
