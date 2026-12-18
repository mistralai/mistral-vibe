//! Keys around the subagent list and child views: draft keeping, Esc, Ctrl+C on the viewed subagent and quit, `s` and `a` stops.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use std::time::Duration;

use vibe_rs::app::App;
use vibe_rs::approval;
use vibe_rs::commands::CommandEvent;
use vibe_rs::focus::Focus;
use vibe_rs::question_app;
use vibe_rs::quit_manager::QuitConfirmKey;
use vibe_rs::server::{ApprovalCallback, PublicChildSession, SessionStatus};
use vibe_rs::subagents::{self, stop};

use crate::support::wired::Wired;
use crate::support::{ctrl, press, send_key, type_text};

fn child(id: &str, status: SessionStatus, turn: Option<&str>) -> PublicChildSession {
    PublicChildSession {
        id: id.into(),
        name: format!("{id}-name"),
        agent_type: "explore".into(),
        status,
        active_turn_id: turn.map(str::to_owned),
        created_at: 1,
        updated_at: 1,
        ..Default::default()
    }
}

/// A main conversation with one running child listed under the composer.
fn listed() -> App {
    let mut app = App::default();
    app.subagents
        .replace_child_session(child("child", SessionStatus::Running, None));
    subagents::refresh(&mut app);
    app
}

/// A wired session viewing `viewed` among `children`.
fn viewing(children: Vec<PublicChildSession>, viewed: &str) -> Wired {
    let mut wired = Wired::ready();
    for child in children {
        wired.app.subagents.replace_child_session(child);
    }
    subagents::refresh(&mut wired.app);
    subagents::show_subagent_chat(&mut wired.app, viewed);
    wired
}

/// The stop requests sent so far: `turn/interrupt` and `session/subagents/interrupt` params.
async fn stops(wired: &mut Wired) -> Vec<(String, Value)> {
    let frames = wired.sent_frames().await;
    frames
        .into_iter()
        .filter_map(|frame| {
            let method = frame["method"].as_str()?.to_owned();
            let stop = method == "turn/interrupt" || method == "session/subagents/interrupt";
            stop.then(|| (method, frame["params"].clone()))
        })
        .collect()
}

fn turn_interrupt(session: &str, turn: &str) -> (String, Value) {
    let params = json!({ "sessionId": session, "expectedTurnId": turn });
    ("turn/interrupt".to_owned(), params)
}

#[tokio::test]
async fn opening_the_subagent_list_from_the_rail_and_back_keeps_the_draft() {
    let mut app = listed();
    type_text(&mut app, "Draft prompt");
    assert!(!send_key(&mut app, ctrl('x')));
    assert!(app.rail.focused, "Ctrl+X reaches the rail");
    assert!(!press(&mut app, KeyCode::Enter));
    assert!(app.subagents.list.focused);
    assert_eq!(app.subagents.list.options.selected(), 0);
    assert_eq!(app.chat_input.input, "Draft prompt");

    assert!(!press(&mut app, KeyCode::Esc));
    assert!(!app.subagents.list.focused);
    assert_eq!(app.focus(), vibe_rs::focus::Focus::Rail);
    assert_eq!(app.chat_input.input, "Draft prompt");
}

#[tokio::test]
async fn ctrl_c_in_a_running_child_view_interrupts_it_once_then_arms_the_quit() {
    let running = vec![child("child", SessionStatus::Running, Some("turn-1"))];
    let mut wired = viewing(running, "child");

    assert!(!wired.send_key(ctrl('c')));
    assert_eq!(stops(&mut wired).await, [turn_interrupt("child", "turn-1")]);
    assert!(!wired.app.quit.is_confirmed(QuitConfirmKey::CtrlC));
    assert_eq!(
        wired.app.subagents.viewed_subagent_id.as_deref(),
        Some("child")
    );
    still_running(&mut wired, "child", "turn-1");

    assert!(!wired.send_key(ctrl('c')), "the stop is sent: arm the quit");
    assert!(wired.app.quit.is_confirmed(QuitConfirmKey::CtrlC));
    assert!(
        stops(&mut wired).await.is_empty(),
        "the turn is not stopped twice"
    );
    assert!(wired.send_key(ctrl('c')), "the confirmed Ctrl+C quits");
}

#[tokio::test]
async fn ctrl_c_in_an_idle_child_view_arms_the_quit_then_quits() {
    let idle = vec![child("child", SessionStatus::Idle, None)];
    let mut wired = viewing(idle, "child");

    assert!(!wired.send_key(ctrl('c')));
    assert!(wired.app.quit.is_confirmed(QuitConfirmKey::CtrlC));
    let child = wired.app.subagents.transcripts.child("child");
    assert!(
        child.is_none_or(|child| child.local_user_messages.is_empty()),
        "no warning"
    );
    assert!(wired.send_key(ctrl('c')), "the confirmed Ctrl+C quits");
    assert!(stops(&mut wired).await.is_empty());
}

/// Whether the requests sent so far answer a callback and stop nothing.
async fn answered_without_a_stop(wired: &mut Wired) -> bool {
    let methods = wired.sent_methods().await;
    let answered = methods.iter().any(|method| method == "callback/result");
    answered && !methods.iter().any(|method| method.ends_with("interrupt"))
}

#[tokio::test]
async fn ctrl_c_in_a_child_view_denies_the_approval_covering_it_without_a_stop() {
    let running = vec![child("child", SessionStatus::Blocked, Some("turn-1"))];
    let mut wired = viewing(running, "child");
    let callback =
        json!({ "callbackId": "approval-1", "sessionId": "child", "detail": {"kind": "approval"} });
    let callback: ApprovalCallback = serde_json::from_value(callback).unwrap();
    wired.app.approval.enqueue(callback).unwrap();
    approval::show_pending(&mut wired.app);
    wired.app.approval.mount_time = None;
    assert_eq!(
        wired.app.focus(),
        Focus::Approval,
        "the box covers the view"
    );

    assert!(!wired.send_key(ctrl('c')));
    assert!(
        answered_without_a_stop(&mut wired).await,
        "the approval is denied"
    );
    assert!(!wired.app.quit.is_confirmed(QuitConfirmKey::CtrlC));
}

#[tokio::test]
async fn ctrl_c_in_a_child_view_over_a_hidden_approval_interrupts_once_then_arms_the_quit() {
    let running = vec![child("child", SessionStatus::Running, Some("turn-1"))];
    let mut wired = viewing(running, "child");
    let callback =
        json!({ "callbackId": "approval-1", "sessionId": "child", "detail": {"kind": "approval"} });
    let callback: ApprovalCallback = serde_json::from_value(callback).unwrap();
    wired.app.approval.enqueue(callback).unwrap();
    approval::show_pending(&mut wired.app);
    wired.app.approval.mount_time = None;
    wired.app.rail.above_answer = true;
    assert_eq!(
        wired.app.focus(),
        Focus::SubagentList,
        "the view hides the approval"
    );

    assert!(!wired.send_key(ctrl('c')));
    assert!(!wired.send_key(ctrl('c')));
    let methods = wired.sent_methods().await;
    let interrupts = methods.iter().filter(|method| *method == "turn/interrupt");
    assert_eq!(interrupts.count(), 1, "one stop, never re-sent");
    assert!(
        !methods.iter().any(|method| method == "callback/result"),
        "the hidden approval is never answered"
    );
    assert!(wired.app.approval.open);
    assert!(wired.app.quit.is_confirmed(QuitConfirmKey::CtrlC));
}

#[tokio::test]
async fn ctrl_c_in_a_child_view_cancels_the_question_covering_it_without_a_stop() {
    let running = vec![child("child", SessionStatus::Blocked, Some("turn-1"))];
    let mut wired = viewing(running, "child");
    let question = json!({"question": "Proceed?", "options": [{"label": "Yes"}, {"label": "No"}]});
    let request = json!({ "questions": [question] });
    let callback = json!({ "callbackId": "q", "sessionId": "child", "detail": {"kind": "user_input", "request": request} });
    assert!(question_app::on_callback_call(
        &mut wired.app,
        &json!({ "callback": callback })
    ));
    wired.app.question_app.mount_time = None;
    assert_eq!(
        wired.app.focus(),
        Focus::Question,
        "the box covers the view"
    );

    assert!(!wired.send_key(ctrl('c')));
    assert!(!wired.app.question_app.open, "the question is cancelled");
    assert!(answered_without_a_stop(&mut wired).await);
    assert!(!wired.app.quit.is_confirmed(QuitConfirmKey::CtrlC));
}

#[tokio::test]
async fn escape_in_a_running_child_view_returns_to_main_without_a_stop() {
    let running = vec![child("child", SessionStatus::Blocked, Some("turn-1"))];
    let mut wired = viewing(running, "child");

    assert!(!wired.press(KeyCode::Esc));
    assert_eq!(wired.app.subagents.viewed_subagent_id, None);
    assert!(stops(&mut wired).await.is_empty());
}

/// The server's update of `child` still running turn `turn`, as a token count change sends it.
fn still_running(wired: &mut Wired, child: &str, turn: &str) {
    let status = json!({ "type": "running", "activeTurnId": turn });
    let update = json!({ "id": child, "name": child, "agentType": "explore", "status": status, "createdAt": 1, "updatedAt": 2 });
    wired.notify(
        "session/childSessionUpdated",
        json!({ "sessionId": "session", "childSession": update }),
    );
}

#[tokio::test]
async fn a_same_turn_update_after_s_does_not_make_the_next_s_stop_again() {
    let running = vec![child("child", SessionStatus::Running, Some("turn-1"))];
    let mut wired = viewing(running, "child");

    wired.type_text("s");
    assert_eq!(stops(&mut wired).await, [turn_interrupt("child", "turn-1")]);
    still_running(&mut wired, "child", "turn-1");

    wired.type_text("s");
    assert!(
        stops(&mut wired).await.is_empty(),
        "the turn is not stopped twice"
    );
}

#[tokio::test]
async fn a_refused_stop_can_be_retried_from_the_view() {
    let mut wired = Wired::refusing();
    wired.app.subagents.replace_child_session(child(
        "child",
        SessionStatus::Running,
        Some("turn-1"),
    ));
    subagents::refresh(&mut wired.app);
    subagents::show_subagent_chat(&mut wired.app, "child");

    wired.type_text("s");
    let event = tokio::time::timeout(Duration::from_secs(5), wired.commands.recv()).await;
    let Ok(Some(CommandEvent::SubagentStopFailed { turns, message })) = event else {
        panic!("the refused stop reports a failure");
    };
    assert_eq!(turns, [("child".to_owned(), "turn-1".to_owned())]);
    assert!(
        message.starts_with("Failed to stop child-name: "),
        "{message}"
    );
    assert!(
        stop::hints(&wired.app).is_empty(),
        "no stop is offered while one is pending"
    );

    stop::failed(&mut wired.app, &turns, "stop-error", &message);
    assert_eq!(
        stop::hints(&wired.app).len(),
        2,
        "s and a are offered again"
    );
    let rows = &wired.app.subagents.transcripts.child("child").unwrap();
    let error = (message, subagents::Severity::Error);
    assert!(
        rows.local_user_messages == [error],
        "the error shows in the open view"
    );
    assert!(!wired.app.view.transcript.contains("stop-error"));
}

#[tokio::test]
async fn a_refused_stop_on_main_shows_its_error_on_main() {
    let mut app = listed();
    let turns = [("child".to_owned(), "turn-1".to_owned())];

    stop::failed(
        &mut app,
        &turns,
        "stop-error",
        "Failed to stop child-name: refused",
    );
    assert!(app.view.transcript.contains("stop-error"));
    let child = app.subagents.transcripts.child("child");
    assert!(child.is_none_or(|child| child.local_user_messages.is_empty()));
}

#[tokio::test]
async fn a_refused_stop_all_lets_every_subagent_be_stopped_again() {
    let mut wired = Wired::refusing();
    for (id, turn) in [("one", "turn-1"), ("two", "turn-2")] {
        let running = child(id, SessionStatus::Running, Some(turn));
        wired.app.subagents.replace_child_session(running);
    }
    subagents::refresh(&mut wired.app);
    subagents::show_subagent_chat(&mut wired.app, "one");

    wired.type_text("a");
    let event = tokio::time::timeout(Duration::from_secs(5), wired.commands.recv()).await;
    let Ok(Some(CommandEvent::SubagentStopFailed { mut turns, .. })) = event else {
        panic!("the refused stop reports a failure");
    };
    turns.sort();
    let both =
        [("one", "turn-1"), ("two", "turn-2")].map(|(id, turn)| (id.to_owned(), turn.to_owned()));
    assert_eq!(turns, both);
    assert!(stop::hints(&wired.app).is_empty());

    stop::failed(
        &mut wired.app,
        &turns,
        "stop-error",
        "Failed to stop subagents: refused",
    );
    assert_eq!(
        stop::hints(&wired.app).len(),
        2,
        "s and a are offered again"
    );
}

fn highlight(app: &mut App, id: &str) {
    let rows = &app.subagents.list.rows;
    let row = rows.iter().position(|row| row.id == id).expect("listed");
    app.subagents.list.options.select(row + 1);
}

#[tokio::test]
async fn s_in_a_child_view_stops_the_highlighted_subagent_not_the_viewed_one() {
    let running = vec![
        child("child", SessionStatus::Running, Some("turn-1")),
        child("other", SessionStatus::Running, Some("turn-2")),
    ];
    let mut wired = viewing(running, "child");
    highlight(&mut wired.app, "other");

    wired.type_text("s");
    assert_eq!(stops(&mut wired).await, [turn_interrupt("other", "turn-2")]);
    assert_eq!(wired.app.chat_input.input, "", "the letter types nothing");
    assert_eq!(
        wired.app.subagents.viewed_subagent_id.as_deref(),
        Some("child")
    );
}

#[tokio::test]
async fn s_on_the_main_row_of_a_child_view_does_nothing() {
    let running = vec![child("child", SessionStatus::Running, Some("turn-1"))];
    let mut wired = viewing(running, "child");
    wired.app.subagents.list.options.select(0);

    wired.type_text("s");
    assert!(stops(&mut wired).await.is_empty());
    assert_eq!(wired.app.chat_input.input, "");
}

#[tokio::test]
async fn a_in_a_child_view_stops_every_subagent() {
    let running = vec![
        child("child", SessionStatus::Idle, None),
        child("other", SessionStatus::Running, Some("turn-2")),
    ];
    let mut wired = viewing(running, "child");

    wired.type_text("s");
    assert!(
        stops(&mut wired).await.is_empty(),
        "s does nothing on an idle child"
    );
    wired.type_text("a");
    let params = json!({ "sessionId": "session", "reason": "Stopped by user" });
    let all = ("session/subagents/interrupt".to_owned(), params);
    assert_eq!(stops(&mut wired).await, [all]);
    assert_eq!(wired.app.chat_input.input, "");
}

#[tokio::test]
async fn escape_from_a_child_view_cancels_the_pending_quit_confirmation() {
    let mut app = listed();
    subagents::show_subagent_chat(&mut app, "child");

    assert!(!send_key(&mut app, ctrl('c')));
    assert!(!press(&mut app, KeyCode::Esc));
    assert_eq!(app.subagents.viewed_subagent_id, None);
    assert!(!app.quit.is_confirmed(QuitConfirmKey::CtrlC));

    assert!(
        !send_key(&mut app, ctrl('c')),
        "the first Ctrl+C on Main only arms the quit"
    );
    assert!(app.quit.is_confirmed(QuitConfirmKey::CtrlC));
    assert!(send_key(&mut app, ctrl('c')));
}

#[tokio::test]
async fn escape_on_the_focused_list_returns_to_the_input_on_main() {
    let mut app = listed();
    assert!(subagents::focus_first(&mut app));
    assert!(!press(&mut app, KeyCode::Down));
    assert_eq!(app.subagents.list.options.selected(), 1);

    assert!(!press(&mut app, KeyCode::Esc));
    assert!(!app.subagents.list.focused);
    assert!(app.view.app_focus);
    assert_eq!(app.subagents.list.options.selected(), 0, "Main row");
    assert_eq!(app.subagents.viewed_subagent_id, None);
    assert!(
        app.overlays.last_escape.is_none(),
        "leaving the list does not arm the double Esc"
    );
}
