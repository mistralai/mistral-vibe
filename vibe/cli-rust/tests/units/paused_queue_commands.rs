//! A paused queue lets idle-only commands such as `/retry` run, and holds back those that would drop it.

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::app::Status;

use crate::feedback_support::notice_text;
use crate::support::wired::Wired;
use crate::support::{press, queued};

/// An idle session whose last turn was interrupted, with a prompt held in the paused queue.
fn paused_session() -> Wired {
    let mut wired = Wired::ready();
    wired.app.session.can_retry = true;
    wired.app.queue.items.push(queued("held", "held prompt"));
    wired.app.queue.paused = true;
    wired
}

#[tokio::test]
async fn retry_runs_while_the_queue_is_paused_and_keeps_it() {
    let mut wired = paused_session();

    assert!(!wired.submit("/retry"));

    assert_eq!(notice_text(&wired.app), None);
    assert!(wired.app.chat_input.full_text().is_empty());
    let frames = wired.sent_frames().await;
    let start = frames
        .iter()
        .find(|frame| frame["method"] == "turn/start")
        .expect("the retry starts a turn");
    assert_eq!(start["params"]["injected"], true);
    assert!(
        !frames
            .iter()
            .any(|frame| frame["method"] == "session/turn/queue/resume"),
        "the queue stays held"
    );
    assert!(wired.app.queue.paused);
    assert_eq!(wired.app.queue.len(), 1);
}

#[tokio::test]
async fn idle_commands_run_while_the_queue_is_paused() {
    let mut wired = paused_session();

    assert!(!wired.submit("/config"));

    assert_eq!(notice_text(&wired.app), None);
    assert!(wired.app.config_screen.open);
}

#[tokio::test]
async fn commands_that_drop_the_queue_wait_for_it() {
    for command in ["/clear", "/rewind", "/resume"] {
        let mut wired = paused_session();

        assert!(!wired.submit(command));

        assert_eq!(
            vibe_rs::commands::waiting::next_command(&wired.app),
            Some(command)
        );
        assert!(wired.app.chat_input.full_text().is_empty(), "{command}");
        assert_eq!(notice_text(&wired.app), None, "{command}");
        assert!(wired.sent_frames().await.is_empty(), "{command}");
    }
}

/// `/compact` keeps its own queue, which a paused queue refuses.
#[tokio::test]
async fn compact_is_refused_on_a_paused_queue() {
    let mut wired = paused_session();

    assert!(!wired.submit("/compact"));

    assert_eq!(wired.app.chat_input.full_text(), "/compact");
    assert_eq!(
        notice_text(&wired.app),
        Some("Slash commands cannot be queued — send the held prompts with Enter or remove them first."),
    );
    assert!(wired.sent_frames().await.is_empty());
}

#[tokio::test]
async fn shell_commands_still_wait_for_a_paused_queue() {
    let mut wired = paused_session();

    assert!(!wired.submit("!ls"));

    assert_eq!(wired.app.chat_input.full_text(), "!ls");
    assert!(notice_text(&wired.app)
        .is_some_and(|text| text.starts_with("Shell commands cannot be queued")));
    assert!(wired.sent_frames().await.is_empty());
}

#[tokio::test]
async fn a_running_turn_still_holds_back_idle_commands() {
    let mut wired = paused_session();
    wired.app.session.status = Status::Generating {
        since: vibe_rs::clock::now(),
    };

    assert!(!wired.submit("/retry"));

    assert_eq!(
        vibe_rs::commands::waiting::next_command(&wired.app),
        Some("/retry")
    );
    assert!(wired.app.chat_input.full_text().is_empty());
    assert_eq!(notice_text(&wired.app), None);
}

#[tokio::test]
async fn double_escape_does_not_open_rewind_on_a_paused_queue() {
    let mut wired = paused_session();
    wired
        .app
        .view
        .transcript
        .add(&json!({"entry": crate::support::message("u1", "user", "first")}));

    press(&mut wired.app, KeyCode::Esc);
    press(&mut wired.app, KeyCode::Esc);

    assert_eq!(wired.app.rewind.entry_id, None);
    assert_eq!(
        notice_text(&wired.app),
        Some("Rewind is not available — send the held prompts with Enter or remove them first.")
    );
    assert!(wired.app.queue.paused);
}
