use serde_json::json;
use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::shell::{self, ShellOperation};
use vibe_rs::commands::submission;
use vibe_rs::commands::waiting::Waiting;
use vibe_rs::config;
use vibe_rs::server::notification;

use crate::feedback_support::notice_text;
use crate::support::{notify, stub, with_status};

#[tokio::test]
async fn shell_commands_typed_during_startup_all_wait_for_it() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = stub();

    app.chat_input.load_full_text("!first".to_owned());
    submission::submit(&mut app, &client, &config_tx);
    app.chat_input.load_full_text("!second".to_owned());
    submission::submit(&mut app, &client, &config_tx);

    assert_eq!(
        app.waiting.iter().cloned().collect::<Vec<_>>(),
        [
            Waiting::Shell("first".into()),
            Waiting::Shell("second".into())
        ]
    );
    assert!(app.chat_input.full_text().is_empty());
    assert!(notice_text(&app).is_none());
}

#[tokio::test]
async fn a_prompt_behind_a_shell_command_waiting_for_startup_is_rejected_and_kept() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = stub();

    app.chat_input.load_full_text("!first".to_owned());
    submission::submit(&mut app, &client, &config_tx);
    app.chat_input.load_full_text("after shell".to_owned());
    submission::submit(&mut app, &client, &config_tx);

    assert_eq!(app.chat_input.full_text(), "after shell");
    assert!(app.queue.is_empty(), "it would run before the command");
    assert_eq!(
        notice_text(&app),
        Some("Prompts cannot be queued behind a `!` command that has not run yet — wait for it to start.")
    );
}

#[tokio::test]
async fn a_prompt_behind_a_shell_command_waiting_for_a_turn_is_rejected_and_kept() {
    let mut app = with_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    app.session.session_id = Some("sess".into());
    app.waiting.push_back(Waiting::Shell("ls".into()));

    assert!(!submit_text(&mut app, "after shell"));

    assert_eq!(app.chat_input.full_text(), "after shell");
    assert!(app.queue.is_empty(), "it would run before the command");
    assert_eq!(
        notice_text(&app),
        Some("Prompts cannot be queued behind a `!` command that has not run yet — wait for it to start.")
    );
}

fn ready_app() -> App {
    let mut app = App::default();
    app.session.session_id = Some("sess".into());
    app.session.status = Status::Ready;
    let (tx, _rx) = mpsc::channel(8);
    app.command_tx = Some(tx);
    app
}

fn shell_running_app() -> App {
    let mut app = ready_app();
    app.session
        .shell_operations
        .push(ShellOperation::new("shell-op"));
    app
}

fn submit_text(app: &mut App, text: &str) -> bool {
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    app.chat_input.load_full_text(text.to_owned());
    submission::submit(app, &stub(), &config_tx)
}

#[tokio::test]
async fn a_prompt_submitted_while_a_shell_command_runs_is_queued_behind_it() {
    let mut app = shell_running_app();

    assert!(!submit_text(&mut app, "after shell"));

    assert!(app.chat_input.full_text().is_empty());
    assert_eq!(app.queue.items.len(), 1);
    assert_eq!(app.queue.items[0].prompt.text, "after shell");
    assert!(
        matches!(app.session.status, Status::Ready),
        "no turn runs until the command's output reached the model"
    );
    assert!(notice_text(&app).is_none());
}

#[tokio::test]
async fn a_slash_command_submitted_while_a_shell_command_runs_waits_for_it() {
    let mut app = shell_running_app();

    assert!(!submit_text(&mut app, "/compact"));

    assert_eq!(
        vibe_rs::commands::waiting::next_command(&app),
        Some("/compact")
    );
    assert!(app.chat_input.full_text().is_empty());
    assert!(notice_text(&app).is_none());
}

#[tokio::test]
async fn a_second_shell_command_runs_beside_a_running_one() {
    let mut app = shell_running_app();

    assert!(!submit_text(&mut app, "!echo second"));

    assert_eq!(app.session.shell_operations.len(), 2);
    assert!(app.chat_input.full_text().is_empty(), "input is cleared");
    assert!(notice_text(&app).is_none(), "nothing is refused");
}

#[tokio::test]
async fn a_shell_command_during_a_turn_runs_at_once_and_leaves_the_loader_to_it() {
    let mut app = ready_app();
    app.session.status = Status::Generating {
        since: vibe_rs::clock::now(),
    };
    app.view.loading.set_label("Thinking");

    assert!(!submit_text(&mut app, "!echo beside"));

    assert_eq!(app.session.shell_operations.len(), 1);
    assert!(app.queue.is_empty(), "the command is not queued");
    assert_eq!(app.view.loading.label(), "Thinking");
    assert!(notice_text(&app).is_none());
}

#[tokio::test]
async fn a_shell_command_on_a_held_queue_is_rejected_and_kept() {
    let mut app = shell_running_app();
    app.queue.paused = true;

    assert!(!submit_text(&mut app, "!echo held"));

    assert_eq!(app.session.shell_operations.len(), 1, "nothing new ran");
    assert_eq!(app.chat_input.full_text(), "!echo held");
    assert!(
        notice_text(&app).is_some_and(|text| text.starts_with("Shell commands cannot be queued"))
    );
}

#[tokio::test]
async fn completing_one_shell_command_keeps_the_other_running() {
    let mut app = shell_running_app();
    app.session
        .shell_operations
        .push(ShellOperation::new("shell-two"));
    settle_terminal_effect(&mut app, "shell-op");

    shell::completed(&mut app, "shell-op", None, true);

    let ids: Vec<&str> = app
        .session
        .shell_operations
        .iter()
        .map(|op| op.id.as_str())
        .collect();
    assert_eq!(ids, ["shell-two"]);
    assert!(notice_text(&app).is_none());
}

#[tokio::test]
async fn a_command_that_ran_during_a_turn_says_its_output_was_left_out() {
    let mut app = shell_running_app();
    settle_terminal_effect(&mut app, "shell-op");

    shell::completed(&mut app, "shell-op", None, false);

    assert!(app.session.shell_operations.is_empty());
    assert_eq!(notice_text(&app), Some(shell::LEFT_OUT_OF_CONTEXT));
}

#[tokio::test]
async fn a_late_reply_from_a_previous_session_shows_no_left_out_notice() {
    let mut app = shell_running_app();
    app.set_session_id("other".into());

    shell::completed(&mut app, "shell-op", None, false);

    assert!(notice_text(&app).is_none());
}

#[tokio::test]
async fn a_shell_command_still_running_takes_the_loader_when_the_turn_ends() {
    let mut app = shell_running_app();
    app.session.status = Status::Generating {
        since: vibe_rs::clock::now(),
    };
    app.view.loading.set_label("Thinking");

    app.set_status(Status::Ready);

    assert!(app.view.command_loading);
    assert_eq!(
        app.view.loading.label(),
        vibe_rs::ui::loading::SHELL_LOADING_STATUS
    );
}

#[tokio::test]
async fn exit_still_exits_while_a_shell_command_runs() {
    let mut app = shell_running_app();

    assert!(
        submit_text(&mut app, "/exit"),
        "the side-channel /exit exits"
    );

    assert!(
        notice_text(&app).is_none(),
        "no cannot-be-queued rejection is shown"
    );
}

#[tokio::test]
async fn a_removed_command_reports_its_removal_while_a_shell_command_runs() {
    let mut app = shell_running_app();

    assert!(!submit_text(&mut app, "/teleport"));

    assert_eq!(app.chat_input.full_text(), "/teleport");
    assert_eq!(app.chat_input.cursor, "teleport".len());
    assert!(app.queue.is_empty(), "nothing reaches the turn queue");
    assert_eq!(
        notice_text(&app),
        Some("/teleport was removed in Vibe 3.1.1.")
    );
}

/// Record the shell effect's terminal form, as the server's history events do.
fn settle_terminal_effect(app: &mut App, id: &str) {
    notify(
        app,
        notification::HISTORY_ENTRY_ADDED,
        json!({"entry": {
            "id": id, "type": "effect", "state": {"status": "completed"}, "detail": {"kind": "shell"}
        }}),
    );
}
