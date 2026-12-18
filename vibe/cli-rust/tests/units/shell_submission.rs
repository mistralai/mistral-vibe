use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::submission;
use vibe_rs::config;

use crate::feedback_support::notice_text;
use crate::support::{stub, with_status};

#[tokio::test]
async fn a_second_shell_command_during_startup_is_rejected_and_preserved() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = stub();

    app.chat_input.load_full_text("!first".to_owned());
    submission::submit(&mut app, &client, &config_tx);
    app.chat_input.load_full_text("!second".to_owned());
    submission::submit(&mut app, &client, &config_tx);

    assert!(vibe_rs::commands::waiting::has_shell(&app));
    assert_eq!(app.chat_input.full_text(), "!second");
    assert_eq!(app.chat_input.cursor, "second".len());
    assert_eq!(
        notice_text(&app),
        Some("Shell commands cannot be queued — wait for the current job to finish.")
    );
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
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Shell("ls".into()));

    assert!(!submit_text(&mut app, "after shell"));

    assert_eq!(app.chat_input.full_text(), "after shell");
    assert!(app.queue.is_empty(), "it would run before the command");
    assert_eq!(
        notice_text(&app),
        Some("Prompts cannot be queued behind a `!` command that has not run yet — wait for it to start.")
    );
}

fn shell_running_app() -> App {
    let mut app = App::default();
    app.session.session_id = Some("sess".into());
    app.session.status = Status::Ready;
    app.session.shell_operation_id = Some("shell-op".into());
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
async fn a_second_shell_command_while_one_runs_is_rejected_and_kept() {
    let mut app = shell_running_app();

    assert!(!submit_text(&mut app, "!echo again"));

    assert_eq!(app.chat_input.full_text(), "!echo again");
    assert!(app.queue.is_empty(), "nothing reaches the turn queue");
    assert_eq!(
        notice_text(&app),
        Some("Shell commands cannot be queued — wait for the current job to finish.")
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
