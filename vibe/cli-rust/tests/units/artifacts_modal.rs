//! The PR window: number/title/state rows, highlight by id, keys, state colors and session switches.

use crossterm::event::KeyCode;
use serde_json::{json, Value};

use vibe_rs::app::{App, Status};
use vibe_rs::artifacts;
use vibe_rs::artifacts_modal;
use vibe_rs::input::handle_priority_key;
use vibe_rs::server::PublicSessionArtifact;
use vibe_rs::ui::pr_row;
use vibe_rs::ui::theme;

use crate::support::{ctrl, press, render, rows, stub};

const SESSION: &str = "00000000-0000-4000-8000-000000000001";
const OTHER: &str = "00000000-0000-4000-8000-000000000003";

fn pr(number: u64, hour: u8, extra: Value) -> PublicSessionArtifact {
    let mut details = json!({ "pullRequestNumber": number });
    if let (Some(details), Value::Object(extra)) = (details.as_object_mut(), extra) {
        details.extend(extra);
    }
    serde_json::from_value(json!({
        "id": format!("a{number}"),
        "sessionId": SESSION,
        "kind": "pull_request",
        "provider": "github",
        "externalKey": format!("github.com/o/r/pull/{number}"),
        "externalUrl": format!("https://github.com/o/r/pull/{number}"),
        "displayTitle": format!("Title {number}"),
        "discoveredAt": format!("2026-10-18T{hour:02}:00:00+00:00"),
        "details": details,
    }))
    .expect("artifact")
}

fn checks(names: &[&str]) -> Value {
    let checks: Vec<Value> = names
        .iter()
        .map(|name| json!({ "name": name, "status": "pass" }))
        .collect();
    json!({ "checks": { "state": "pass", "checks": checks } })
}

fn open_with(list: Vec<PublicSessionArtifact>) -> App {
    let mut app = App::default();
    app.set_status(Status::Ready);
    app.session.session_id = Some(SESSION.into());
    app.session.cwd = Some("/tmp/project".into());
    app.session.tokens = (0, 600_000);
    app.artifacts_modal.enabled = true;
    artifacts::apply_list(&mut app, SESSION, list);
    artifacts_modal::open(&mut app, &stub());
    app
}

fn screen(app: &mut App, height: u16) -> Vec<String> {
    rows(&render(100, height, |f| app.draw(f)))
}

fn row_of(lines: &[String], text: &str) -> usize {
    lines
        .iter()
        .position(|line| line.contains(text))
        .unwrap_or_else(|| panic!("{text} not on screen"))
}

fn selected_id(app: &App) -> Option<String> {
    artifacts_modal::selected(app).map(|artifact| artifact.id.clone())
}

#[tokio::test]
async fn rows_show_the_number_title_and_state_only() {
    let mut app = open_with(vec![
        pr(1, 10, json!({})),
        pr(2, 11, checks(&["build", "lint"])),
    ]);
    let lines = screen(&mut app, 30);
    let title = row_of(&lines, "┌─ Pull Requests 2 ");
    assert_eq!(row_of(&lines, "● #2  Title 2  open"), title + 1);
    assert_eq!(row_of(&lines, "● #1  Title 1  open"), title + 2);
    assert_eq!(
        row_of(&lines, "Esc close"),
        title + 4,
        "the composer's height"
    );
    let shown = |text: &str| lines.iter().any(|line| line.contains(text));
    assert!(!shown("build") && !shown("https://"), "no checks, no URL");
}

#[tokio::test]
async fn an_overflowing_list_clips_at_a_third_of_the_screen() {
    let list = (1..=30).map(|n| pr(n, 0, json!({}))).collect();
    let mut app = open_with(list);
    let lines = screen(&mut app, 40);
    let title = row_of(&lines, "Pull Requests 30");
    assert_eq!(
        row_of(&lines, "Esc close"),
        title + 12,
        "11 rows of a 40-row screen"
    );
}

#[tokio::test]
async fn a_narrow_box_shrinks_the_title_and_keeps_the_state() {
    let mut app = open_with(vec![pr(1234567, 10, json!({})), pr(2, 11, json!({}))]);
    let lines = rows(&render(32, 30, |f| app.draw(f)));
    let y = row_of(&lines, "● #1234567");
    assert!(lines[y].contains("Title 123…"), "{:?}", lines[y]);
    assert!(lines[y].contains("open"), "{:?}", lines[y]);
    assert!(lines[y].ends_with('│'), "{:?}", lines[y]);
}

#[tokio::test]
async fn a_narrow_box_shortens_a_long_status_after_the_title() {
    let blocked = json!({ "state": "open", "prStatus": "action_needed", "prStatusReason": "changes_requested" });
    let mut app = open_with(vec![pr(1234567, 10, blocked)]);
    let lines = rows(&render(32, 30, |f| app.draw(f)));
    let y = row_of(&lines, "● #1234567");
    assert!(!lines[y].contains("Title"), "{:?}", lines[y]);
    assert!(lines[y].contains("open · ✗ chan…"), "{:?}", lines[y]);
    assert!(lines[y].ends_with('│'), "{:?}", lines[y]);
}

#[tokio::test]
async fn a_live_artifact_keeps_the_highlighted_one() {
    let mut app = open_with(vec![pr(1, 10, json!({})), pr(2, 11, json!({}))]);
    press(&mut app, KeyCode::Down);
    assert_eq!(selected_id(&app).as_deref(), Some("a1"));
    artifacts::upsert(&mut app, pr(3, 12, json!({})));
    assert_eq!(selected_id(&app).as_deref(), Some("a1"));
    artifacts::upsert(&mut app, pr(2, 13, json!({ "state": "merged" })));
    assert_eq!(selected_id(&app).as_deref(), Some("a1"));
}

#[tokio::test]
async fn page_and_edge_keys_clamp() {
    let list = (1..=6).map(|n| pr(n, 10 + n as u8, json!({}))).collect();
    let mut app = open_with(list);
    screen(&mut app, 10);
    let page = usize::from(app.artifacts_modal.list_area.height);
    assert!((1..5).contains(&page), "page {page}");
    press(&mut app, KeyCode::End);
    assert_eq!(app.artifacts_modal.list.selected(), 5);
    press(&mut app, KeyCode::PageDown);
    assert_eq!(app.artifacts_modal.list.selected(), 5);
    press(&mut app, KeyCode::PageUp);
    assert_eq!(app.artifacts_modal.list.selected(), 5 - page);
    press(&mut app, KeyCode::Home);
    assert_eq!(app.artifacts_modal.list.selected(), 0);
    press(&mut app, KeyCode::PageUp);
    assert_eq!(app.artifacts_modal.list.selected(), 0);
    press(&mut app, KeyCode::PageDown);
    assert_eq!(app.artifacts_modal.list.selected(), page);
}

#[tokio::test]
async fn ctrl_c_closes_the_modal_without_arming_quit_or_clearing_the_hidden_draft() {
    let mut app = open_with(vec![pr(1, 10, json!({})), pr(2, 11, json!({}))]);
    app.chat_input.input = "my long unsent draft".into();
    let exit = handle_priority_key(&mut app, &stub(), ctrl('c'));
    assert_eq!(exit, Some(false));
    assert!(!artifacts_modal::is_open(&app));
    assert!(app.quit.active().is_none());
    assert_eq!(app.chat_input.full_text(), "my long unsent draft");
}

#[tokio::test]
async fn ctrl_c_closes_the_modal_over_a_viewed_subagent_without_arming_quit() {
    let mut app = open_with(vec![pr(1, 10, json!({})), pr(2, 11, json!({}))]);
    app.subagents.viewed_subagent_id = Some("child".into());
    let exit = handle_priority_key(&mut app, &stub(), ctrl('c'));
    assert_eq!(exit, Some(false));
    assert!(!artifacts_modal::is_open(&app));
    assert!(app.quit.active().is_none());
}

#[tokio::test]
async fn the_dot_and_state_take_the_lifecycle_color_and_a_needed_action_is_red() {
    let mut app = open_with(vec![
        pr(
            1,
            10,
            json!({ "state": "open", "prStatus": "action_needed", "prStatusReason": "checks_failing" }),
        ),
        pr(2, 11, json!({ "state": "draft" })),
        pr(3, 12, json!({ "state": "merged" })),
        pr(4, 13, json!({ "state": "closed" })),
    ]);
    press(&mut app, KeyCode::Down);
    let buffer = render(100, 30, |f| app.draw(f));
    let lines = rows(&buffer);
    let cell = |y: usize, text: &str| {
        let x = lines[y][..lines[y].find(text).expect(text)].chars().count();
        buffer[(x as u16, y as u16)].fg
    };
    for (label, word, color) in [
        ("#1", "open", theme::text_success()),
        ("#2", "draft", theme::muted()),
        ("#4", "closed", theme::text_error()),
    ] {
        let y = row_of(&lines, &format!("● {label}  "));
        assert_eq!(cell(y, "●"), color, "{label}");
        assert_eq!(cell(y, word), color, "{label}");
    }
    let y = row_of(&lines, "● #1  ");
    assert_eq!(cell(y, "✗ CI failing"), theme::text_error());
}

#[tokio::test]
async fn a_read_for_another_session_is_ignored() {
    let mut app = open_with(vec![pr(1, 10, json!({}))]);
    artifacts::apply_list(&mut app, OTHER, vec![pr(2, 11, json!({}))]);
    assert_eq!(app.session.artifacts.len(), 1);
}

#[tokio::test]
async fn a_session_switch_drops_the_old_artifacts_and_closes_the_modal() {
    let mut app = open_with(vec![pr(1, 10, json!({})), pr(2, 11, json!({}))]);
    app.session.artifacts_session = Some(SESSION.into());
    app.set_session_id(OTHER.into());
    // Before any frame: the next draw never shows the old session's list.
    assert!(app.session.artifacts.is_empty());
    assert!(!artifacts_modal::is_open(&app));
    artifacts::follow_session(&mut app, &stub());
    assert_eq!(app.session.artifacts_session.as_deref(), Some(OTHER));
    // The old session's late answer is dropped; the new session's lands.
    artifacts::apply_list(&mut app, SESSION, vec![pr(1, 10, json!({}))]);
    assert!(app.session.artifacts.is_empty());
    artifacts::apply_list(&mut app, OTHER, vec![pr(3, 12, json!({}))]);
    assert_eq!(app.session.artifacts.len(), 1);
}

#[tokio::test]
async fn a_switch_away_and_back_reads_the_list_again() {
    let mut app = open_with(vec![pr(1, 10, json!({}))]);
    app.session.artifacts_session = Some(SESSION.into());
    app.set_session_id(OTHER.into());
    app.set_session_id(SESSION.into());
    assert!(app.session.artifacts.is_empty());
    assert_eq!(
        app.session.artifacts_session, None,
        "the next frame re-reads it"
    );
}

#[tokio::test]
async fn the_same_session_reads_nothing_again() {
    let mut app = open_with(vec![pr(1, 10, json!({}))]);
    app.session.artifacts_session = Some(SESSION.into());
    artifacts::follow_session(&mut app, &stub());
    assert_eq!(app.session.artifacts.len(), 1);
    assert!(artifacts_modal::is_open(&app));
}

#[test]
fn each_row_shows_its_status_after_the_lifecycle_color() {
    let cases = [
        (json!({ "state": "open" }), "open", theme::text_success()),
        (
            json!({ "state": "open", "prStatus": "mergeable" }),
            "open · mergeable",
            theme::text_success(),
        ),
        (
            json!({ "state": "open", "prStatus": "action_needed", "prStatusReason": "checks_failing" }),
            "open · ✗ CI failing",
            theme::text_success(),
        ),
        (
            json!({ "state": "open", "prStatus": "waiting", "prStatusReason": "checks_pending" }),
            "open · CI running",
            theme::text_success(),
        ),
        (
            json!({ "state": "open", "isInMergeQueue": true }),
            "queued",
            theme::text_warning(),
        ),
        (
            json!({ "state": "reopened", "prStatus": "action_needed" }),
            "open · ✗ action needed",
            theme::text_success(),
        ),
        (json!({ "state": "draft" }), "draft", theme::muted()),
        (json!({ "state": "merged" }), "merged", theme::merged()),
        (json!({ "state": "closed" }), "closed", theme::text_error()),
    ];
    for (details, status, color) in cases {
        let pr = pr(1, 10, details.clone());
        assert_eq!(
            (pr_row::status(&pr), pr_row::color(&pr)),
            (status.to_owned(), color),
            "{details}"
        );
    }
}
