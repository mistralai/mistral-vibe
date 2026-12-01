//! Rewind prompt navigation edges (the last prompt, local command rows, a running turn) and the re-send that stops running processes.

use std::time::Duration;

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::focus::Focus;
use vibe_rs::rewind;
use vibe_rs::ui_event::{self, UiEvent};

use crate::common::entries::{msg, user};
use crate::support::key;
use crate::support::wired::{generating, Wired};

/// An idle session whose transcript holds `hello` (u0) and `world` (u1),
/// optionally with a local command status row between them.
fn harness(command_row: bool) -> Wired {
    let mut h = Wired::ready();
    h.app.view.transcript.add(&user("u0", "hello").wrapped());
    if command_row {
        let row = msg("status", "command_status", "Session renamed.");
        h.app
            .view
            .transcript
            .add(&row.completed().local().wrapped());
    }
    h.app.view.transcript.add(&user("u1", "world").wrapped());
    h
}

fn rewind_key(h: &mut Wired, code: KeyCode) {
    rewind::handle_key(&mut h.app, &h.client, key(code));
}

/// Receive the `session/rewind/read` the last key sent and apply its answer;
/// returns the requested entry id.
async fn answer_read(h: &mut Wired) -> String {
    let frame = h.next_frame().await;
    assert_eq!(frame["method"], "session/rewind/read");
    assert_eq!(frame["params"]["sessionId"], "session");
    let event = tokio::time::timeout(Duration::from_secs(5), h.events.recv()).await;
    let Ok(Some(UiEvent::Rewind(event))) = event else {
        panic!("the read is answered");
    };
    ui_event::apply(&mut h.app, &h.client, event.into());
    frame["params"]["entryId"]
        .as_str()
        .expect("entry id")
        .to_owned()
}

async fn enter_rewind(h: &mut Wired) {
    h.press(KeyCode::Esc);
    h.press(KeyCode::Esc);
    assert_eq!(answer_read(h).await, "u1");
}

#[tokio::test]
async fn left_and_right_step_through_the_user_prompts() {
    let mut h = harness(false);
    enter_rewind(&mut h).await;
    rewind_key(&mut h, KeyCode::Left);
    assert_eq!(answer_read(&mut h).await, "u0");
    assert_eq!(h.app.rewind.entry_id.as_deref(), Some("u0"));
    rewind_key(&mut h, KeyCode::Right);
    assert_eq!(answer_read(&mut h).await, "u1");
    assert_eq!(h.app.rewind.entry_id.as_deref(), Some("u1"));
    rewind_key(&mut h, KeyCode::Right);
    assert_eq!(h.app.rewind.entry_id.as_deref(), Some("u1"));
}

#[tokio::test]
async fn rewind_skips_local_command_rows() {
    let mut h = harness(true);
    let ids: Vec<_> = h
        .app
        .view
        .transcript
        .user_messages()
        .into_iter()
        .map(|(_, id, _)| id)
        .collect();
    assert_eq!(ids, ["u0", "u1"]);
    enter_rewind(&mut h).await;
    rewind_key(&mut h, KeyCode::Left);
    assert_eq!(answer_read(&mut h).await, "u0");
}

#[tokio::test]
async fn rewind_does_not_open_while_a_turn_is_running() {
    let mut h = harness(false);
    h.app.session.status = generating();
    rewind::start(&mut h.app, &h.client);
    assert!(!h.app.rewind.open);
    assert_eq!(h.app.focus(), Focus::Composer);
}

#[tokio::test]
async fn stopping_the_running_processes_resends_the_same_rewind() {
    let mut h = harness(false);
    enter_rewind(&mut h).await;
    rewind_key(&mut h, KeyCode::Enter);
    rewind_key(&mut h, KeyCode::Down);
    rewind_key(&mut h, KeyCode::Enter);
    let mut refused = h.frames.recv().await.expect("the fork rewind is sent");
    assert_eq!(refused["method"], "session/rewind");
    assert_eq!(refused["params"].get("stopBackgroundProcesses"), None);
    let event = rewind::Event::ProcessesRunning {
        entry_id: "u1".into(),
        inplace: false,
        commands: vec!["sleep 30".into()],
        message: "Cannot rewind yet.".into(),
    };
    ui_event::apply(&mut h.app, &h.client, UiEvent::Rewind(event));
    rewind_key(&mut h, KeyCode::Enter);
    let resent = h.frames.recv().await.expect("the rewind is sent again");
    refused["params"]["stopBackgroundProcesses"] = json!(true);
    assert_eq!(resent["method"], "session/rewind");
    assert_eq!(resent["params"], refused["params"]);
    // Stopping waits for each process to exit: no key sends a rewind meanwhile,
    // not a repeat Enter, Escape back to the choice, nor another message.
    rewind_key(&mut h, KeyCode::Enter);
    rewind_key(&mut h, KeyCode::Esc);
    rewind_key(&mut h, KeyCode::Enter);
    rewind_key(&mut h, KeyCode::Left);
    rewind_key(&mut h, KeyCode::Enter);
    let repeat = tokio::time::timeout(Duration::from_millis(200), h.frames.recv()).await;
    assert!(repeat.is_err(), "a repeat confirm sent {repeat:?}");
}
