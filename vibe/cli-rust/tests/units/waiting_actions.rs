//! The operation in flight gates waiting actions and stamps its reply: Tab, a full reply channel, a session switch.

use std::time::Duration;

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::app::Status;
use vibe_rs::commands::reply::{self, Reply};
use vibe_rs::commands::waiting::{self, Waiting};
use vibe_rs::commands::{gate, CommandEvent};
use vibe_rs::server::PublicSessionState;

use crate::support::wired::Wired;
use crate::support::{message, queued, settle};

/// Tab would interrupt the turn and run `/clear`, which drops the prompts queued behind the turn: it neither runs nor offers to.
#[tokio::test]
async fn tab_leaves_a_clear_that_would_drop_the_queued_prompts() {
    for paused in [false, true] {
        let mut wired = Wired::generating();
        wired.app.session.active_turn_id = Some("t-1".into());
        wired.app.queue.items.push(queued("next", "next"));
        wired.app.queue.paused = paused;
        wired
            .app
            .waiting
            .push_back(Waiting::Command("/clear".into()));

        assert!(!gate::tab_runs(&wired.app), "paused: {paused}");
        wired.press(KeyCode::Tab);

        assert_eq!(waiting::next_command(&wired.app), Some("/clear"));
        assert_eq!(wired.app.session.active_turn_id.as_deref(), Some("t-1"));
        assert_eq!(wired.app.queue.len(), 1, "the queued prompt stays");
        assert!(wired.app.operation.is_none(), "nothing was cleared");
    }
}

/// Tab runs the waiting command its hint names, not a `/compact` queued ahead of it, which waits for the interrupted turn to end.
#[tokio::test]
async fn tab_runs_the_command_behind_a_queued_compact() {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("t-1".into());
    wired.app.waiting.push_back(Waiting::Compact {
        command: "/compact".into(),
        kept: false,
    });
    wired
        .app
        .waiting
        .push_back(Waiting::Command("/config".into()));

    assert!(gate::tab_runs(&wired.app));
    wired.press(KeyCode::Tab);

    assert_eq!(waiting::next_command(&wired.app), None, "/config ran");
    assert!(
        !vibe_rs::operation::compacting(&wired.app),
        "no compaction started"
    );
    assert!(vibe_rs::commands::compact_queue::kept_through_interrupt(
        &wired.app
    ));
}

/// Between queued turns no turn runs for Tab to stop: it leaves the next queued prompt alone.
#[tokio::test]
async fn tab_between_queued_turns_leaves_the_next_prompt_alone() {
    let mut wired = Wired::generating();
    let mut next = queued("next", "next");
    next.queue_item_id = Some("q-next".into());
    next.ever_sent = true;
    wired.app.queue.items.push(next);
    assert!(!wired.submit("/config"));

    assert!(!gate::tab_runs(&wired.app));
    wired.press(KeyCode::Tab);

    assert!(wired.app.queue.cancelled.is_none());
    assert_eq!(waiting::next_command(&wired.app), Some("/config"));
}

/// A command typed for the session the user leaves never runs on the one they switch to.
#[tokio::test]
async fn a_session_switch_drops_the_waiting_commands() {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("t-1".into());
    assert!(!wired.submit("/clear"));
    assert_eq!(waiting::next_command(&wired.app), Some("/clear"));

    let other = json!({"eventId": 3, "session": {"id": "other"}, "history": []});
    let other: PublicSessionState = serde_json::from_value(other).expect("a session state");
    vibe_rs::sessions_page::adopt::adopt(&mut wired.app, &wired.client, &other, "Resumed");

    assert!(wired.app.waiting.is_empty());
}

/// A `/compact` never queues behind a waiting command: its barrier would hold the prompts that command waits for.
#[tokio::test]
async fn a_compact_is_refused_behind_a_waiting_command() {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("t-1".into());
    assert!(!wired.submit("/reload"));
    assert_eq!(waiting::next_command(&wired.app), Some("/reload"));

    assert!(!wired.submit("/compact"));

    assert!(!waiting::has_compact(&wired.app));
}

/// A `/compact` reply waits for room in a full command channel instead of being lost with the compaction stuck.
#[tokio::test]
async fn a_compact_reply_lands_through_a_full_command_channel() {
    let mut wired = Wired::ready();
    let row = json!({"entry": message("m-1", "user", "hello")});
    wired.app.view.transcript.add(&row);
    let tx = wired.app.command_tx.clone().expect("a command channel");
    let mut fillers = 0;
    while tx.try_send(CommandEvent::Status("filler".into())).is_ok() {
        fillers += 1;
    }

    assert!(!wired.submit("/compact"));
    assert!(vibe_rs::operation::compacting(&wired.app));
    settle().await;
    for _ in 0..fillers {
        let filler = wired.commands.recv().await;
        assert!(matches!(filler, Some(CommandEvent::Status(_))));
    }

    let event = tokio::time::timeout(Duration::from_secs(5), wired.commands.recv())
        .await
        .expect("the reply lands once there is room")
        .expect("an event");
    let CommandEvent::Operation { operation, reply } = event else {
        panic!("expected the compaction's reply");
    };
    reply::apply(&mut wired.app, &wired.client, operation, reply);
    assert!(wired.app.operation.is_none(), "the compaction ended");
}

fn new_session() -> Box<PublicSessionState> {
    let state = json!({"eventId": 5, "session": {"id": "new-session"}, "history": []});
    Box::new(serde_json::from_value(state).expect("a session state"))
}

fn cleared() -> Reply {
    Reply::Cleared {
        state: new_session(),
        previous_session_id: None,
        seed: None,
    }
}

/// A `/clear` reply that lands after the user switched sessions does not replace the session they switched to.
#[tokio::test]
async fn a_clear_reply_after_a_session_switch_is_dropped() {
    let mut wired = Wired::ready();
    assert!(!wired.submit("/clear"));
    let operation = wired.app.operation.clone().expect("the clear is in flight");
    assert!(!wired.submit("/config"), "a command waits for the clear");
    assert_eq!(waiting::next_command(&wired.app), Some("/config"));

    let resumed = json!({"eventId": 9, "session": {"id": "resumed"}, "history": [
        message("r-1", "user", "kept"),
    ]});
    let resumed: PublicSessionState = serde_json::from_value(resumed).expect("a session state");
    vibe_rs::sessions_page::adopt::adopt(&mut wired.app, &wired.client, &resumed, "Resumed");
    reply::apply(&mut wired.app, &wired.client, operation, cleared());

    assert_eq!(wired.app.session.session_id.as_deref(), Some("resumed"));
    assert!(wired.app.view.transcript.contains("r-1"));
    assert!(wired.app.operation.is_none());
    assert!(
        gate::command(&wired.app, "/config").is_none(),
        "the switch ended the gate"
    );
}

/// The reply of the `/clear` still in flight adopts its new session.
#[tokio::test]
async fn the_current_clear_reply_adopts_the_new_session() {
    let mut wired = Wired::ready();
    assert!(!wired.submit("/clear"));
    let operation = wired.app.operation.clone().expect("the clear is in flight");

    reply::apply(&mut wired.app, &wired.client, operation, cleared());

    assert_eq!(wired.app.session.session_id.as_deref(), Some("new-session"));
    assert!(wired.app.operation.is_none());
    assert!(matches!(wired.app.session.status, Status::Ready));
}
