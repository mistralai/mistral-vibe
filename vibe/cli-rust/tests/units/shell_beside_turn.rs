//! A `!` command still running when the turn beside it ends: the loader, keys, queue, `/compact` and outcome.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::commands::shell::{self, ShellOperation};
use vibe_rs::program_status::{encode_report, ProgramState};
use vibe_rs::server::notification;
use vibe_rs::ui::loading::SHELL_LOADING_STATUS;

use crate::common::entries::user;
use crate::support::wired::Wired;
use crate::support::{ctrl, message, queued};

/// A turn `t-1` running, with a `!` command `shell-op` started beside it.
fn turn_with_shell() -> Wired {
    let mut wired = Wired::generating();
    wired.app.session.active_turn_id = Some("t-1".into());
    let mut op = ShellOperation::new("shell-op");
    op.request_started = true;
    op.turn_id = Some("t-1".into());
    wired.app.session.shell_operations.push(op);
    wired
}

/// The same, with the prompt `next` queued behind the turn.
fn turn_with_shell_and_prompt() -> Wired {
    let mut wired = turn_with_shell();
    queue_prompt(&mut wired.app);
    wired
}

/// The prompt `next`, accepted by the server and shown as a pending row.
fn queue_prompt(app: &mut App) {
    app.queue.items.push(queued("next", "next"));
    let row = user("next", "next")
        .completed()
        .local()
        .set("pending", true);
    app.view.transcript.add(&row.wrapped());
}

fn turn_completed(wired: &mut Wired) {
    turn_ended(wired, "t-1", "completed");
}

fn turn_ended(wired: &mut Wired, id: &str, status: &str) {
    let turn = json!({"id": id, "sessionId": "session", "status": status});
    wired.notify(
        notification::TURN_COMPLETED,
        json!({"sessionId": "session", "turn": turn}),
    );
}

/// The server starts the queued prompt `next` as turn `t-2`.
fn next_turn_started(wired: &mut Wired) {
    let turn = json!({"id": "t-2", "sessionId": "session", "queueItemId": "q-next"});
    wired.notify(
        notification::TURN_STARTED,
        json!({"sessionId": "session", "turn": turn}),
    );
}

fn report_program_status(wired: &mut Wired) {
    wired.app.terminal_notifier.configure(true, true);
    wired.app.terminal_notifier.enable_program_reports(true);
}

fn queue_emptied(wired: &mut Wired) {
    wired.notify(
        notification::TURN_QUEUE_UPDATED,
        json!({"sessionId": "session", "queue": {"paused": false, "items": []}}),
    );
}

/// The command's final entry lands, then its answer, and the waiting actions run, as the event loop does.
fn shell_ends(wired: &mut Wired, status: &str, injected: bool) {
    wired.notify(
        notification::HISTORY_ENTRY_ADDED,
        json!({"entry": {
            "id": "shell-op", "type": "effect", "state": {"status": status}, "detail": {"kind": "shell"}
        }}),
    );
    shell::completed(&mut wired.app, "shell-op", None, injected);
    vibe_rs::commands::waiting::flush(&mut wired.app, &wired.client, &wired.config_tx);
}

async fn requests(wired: &mut Wired, method: &str) -> Vec<Value> {
    wired
        .sent_frames()
        .await
        .into_iter()
        .filter(|frame| frame["method"] == method)
        .collect()
}

#[tokio::test]
async fn a_turn_ending_with_a_prompt_queued_hands_the_line_and_esc_to_the_shell_command() {
    let mut wired = turn_with_shell_and_prompt();

    turn_completed(&mut wired);

    assert!(
        matches!(wired.app.session.status, Status::Ready),
        "the server holds the prompt behind the command"
    );
    assert!(wired.app.view.command_loading);
    assert_eq!(wired.app.view.loading.label(), SHELL_LOADING_STATUS);
    wired.press(KeyCode::Esc);
    let sent = requests(&mut wired, "session/shellCommand").await;
    assert_eq!(sent.len(), 1, "Esc interrupts the command");
    assert_eq!(sent[0]["params"]["action"], "interrupt");
    assert_eq!(wired.app.queue.cancelled, None, "the queued prompt is kept");
}

#[tokio::test]
async fn dropping_the_queued_prompt_then_ending_the_shell_command_leaves_the_session_idle() {
    let mut wired = turn_with_shell_and_prompt();
    turn_completed(&mut wired);

    wired.send_key(ctrl('c'));
    queue_emptied(&mut wired);
    shell_ends(&mut wired, "completed", true);

    assert!(wired.app.queue.items.is_empty());
    assert!(matches!(wired.app.session.status, Status::Ready));
    assert!(!wired.app.view.command_loading);
    assert_eq!(wired.app.queue.cancelled, None);
}

#[tokio::test]
async fn the_last_shell_command_ending_leaves_the_held_prompt_to_the_server() {
    let mut wired = turn_with_shell_and_prompt();
    turn_completed(&mut wired);

    shell_ends(&mut wired, "completed", true);
    assert!(
        matches!(wired.app.session.status, Status::Ready),
        "the server may pause the queue instead of starting the prompt"
    );
    assert!(!wired.app.view.command_loading);
    next_turn_started(&mut wired);

    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));
}

#[tokio::test]
async fn a_prompt_dropped_while_a_shell_command_runs_leaves_the_session_idle_once_it_ends() {
    let mut wired = Wired::ready();
    queue_prompt(&mut wired.app);
    vibe_rs::message_queue::follow(&mut wired.app);
    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));
    wired
        .app
        .session
        .shell_operations
        .push(ShellOperation::new("shell-op"));

    wired.send_key(ctrl('c'));
    assert!(wired.app.queue.items.is_empty());
    assert!(
        matches!(wired.app.session.status, Status::Generating { .. }),
        "the running command holds the busy state"
    );
    shell_ends(&mut wired, "completed", true);

    assert!(matches!(wired.app.session.status, Status::Ready));
}

#[tokio::test]
async fn a_compact_queued_behind_the_turn_waits_for_a_shell_command_still_running() {
    let mut wired = turn_with_shell();
    wired
        .app
        .view
        .transcript
        .add(&json!({"entry": message("m-1", "user", "hello")}));
    assert!(!wired.submit("/compact"));
    assert!(
        !vibe_rs::commands::compact_queue::runs_now(&wired.app),
        "interrupting the turn would not start it"
    );

    turn_completed(&mut wired);
    assert!(
        requests(&mut wired, "session/compact").await.is_empty(),
        "the command's entry would land on the session the compaction replaces"
    );
    shell_ends(&mut wired, "completed", true);

    assert_eq!(requests(&mut wired, "session/compact").await.len(), 1);
}

#[tokio::test]
async fn a_turn_ending_after_a_failed_shell_command_beside_it_keeps_the_failure_on_show() {
    for status in ["completed", "interrupted"] {
        let mut wired = turn_with_shell();
        report_program_status(&mut wired);

        shell_ends(&mut wired, "failed", false);
        turn_ended(&mut wired, "t-1", status);

        assert_eq!(
            vibe_rs::terminal_notifier::take_program_report(&mut wired.app),
            Some(encode_report(ProgramState::Error, "Shell command failed")),
            "a turn {status} after it"
        );
    }
}

#[tokio::test]
async fn a_failed_shell_command_leaves_the_prompt_queued_behind_it_the_outcome_in_either_event_order(
) {
    for answer_first in [true, false] {
        let mut wired = Wired::ready();
        report_program_status(&mut wired);
        let op = ShellOperation::new("shell-op");
        wired.app.session.shell_operations.push(op);
        queue_prompt(&mut wired.app);

        if answer_first {
            shell_ends(&mut wired, "failed", true);
            next_turn_started(&mut wired);
        } else {
            next_turn_started(&mut wired);
            shell_ends(&mut wired, "failed", true);
        }
        turn_ended(&mut wired, "t-2", "completed");

        assert_eq!(
            vibe_rs::terminal_notifier::take_program_report(&mut wired.app),
            Some(encode_report(ProgramState::Done, "Vibe")),
            "the command answered first: {answer_first}"
        );
    }
}
