//! What a session shows while it reconnects to the shared app server, once back, or after giving up.

use std::time::{Duration, Instant};

use serde_json::json;
use tokio::io::AsyncWriteExt;
use vibe_rs::app::{App, Status};
use vibe_rs::event_loop::reconnect;
use vibe_rs::server::{Client, Launch, Notification};
use vibe_rs::shared_server::endpoint::SharedEndpoint;
use vibe_rs::shared_server::heartbeat::STUCK_AFTER;
use vibe_rs::shared_server::reconnect::{window, Target, STABLE_AFTER};

use crate::support::{render, rows, stub};

pub(crate) const SESSION: &str = "0190f0e4-aaaa-7000-8000-00000000abcd";
pub(crate) const LEFT: Duration = Duration::from_secs(180);

pub(crate) fn saved_session(status: Status, endpoint: Option<SharedEndpoint>) -> App {
    let mut app = App::default();
    app.set_session_id(SESSION.to_owned());
    app.session.session_log_enabled = true;
    app.session.session_persisted = true;
    app.reconnect.target = Some(Target {
        build: "build-1".into(),
        endpoint,
    });
    app.set_status(status);
    app
}

fn generating() -> Status {
    Status::Generating {
        since: vibe_rs::clock::now(),
    }
}

pub(crate) fn launch() -> Launch {
    Launch {
        program: "/nonexistent/vibe-app-server".into(),
        args: Vec::new(),
        cwd: None,
    }
}

pub(crate) fn transcript_text(app: &mut App) -> String {
    rows(&render(400, 40, |frame| vibe_rs::ui::draw(app, frame))).concat()
}

#[test]
fn a_crash_starts_a_reconnect_only_for_a_saved_shared_session() {
    let mut app = saved_session(Status::Ready, None);
    assert!(reconnect::should_start(&mut app, true, None));
    assert!(!reconnect::should_start(&mut app, true, Some("stop")));
    app.session.session_persisted = false;
    assert!(!reconnect::should_start(&mut app, true, None));
    let mut app = saved_session(Status::Ready, None);
    app.reconnect.target = None;
    assert!(!reconnect::should_start(&mut app, true, None));
}

#[test]
fn reconnecting_locks_the_session_behind_a_status_line() {
    let mut app = saved_session(generating(), None);
    reconnect::begin(&mut app, 1, LEFT);
    assert!(matches!(app.session.status, Status::Failed));
    assert!(app.server_closed, "Ctrl+C exits at once meanwhile");
    assert!(app.view.command_loading);
    assert_eq!(app.view.loading.label(), reconnect::label(1, LEFT));
    let text = transcript_text(&mut app);
    assert!(text.contains(reconnect::RECONNECTING), "{text}");
    assert!(!text.contains(reconnect::CALLBACKS_LOST), "{text}");
    assert!(matches!(
        app.reconnect.interrupted,
        Some(Status::Generating { .. })
    ));
}

#[test]
fn approvals_open_when_the_server_died_are_dropped_and_said_lost() {
    let mut app = saved_session(generating(), None);
    for id in ["a", "b"] {
        let approval: vibe_rs::server::ApprovalCallback =
            serde_json::from_value(json!({"callbackId": id, "detail": {"kind": "approval"}}))
                .unwrap();
        app.approval.enqueue(approval).unwrap();
    }
    vibe_rs::approval::show_pending(&mut app);
    assert!(app.callback_waiting());
    reconnect::begin(&mut app, 1, LEFT);
    assert!(app.approval.active.is_none());
    assert!(!app.approval.has_pending());
    assert!(!app.callback_waiting(), "nothing left to answer");
    let text = transcript_text(&mut app);
    assert!(text.contains(reconnect::CALLBACKS_LOST), "{text}");
}

#[tokio::test]
async fn a_reconnect_puts_the_session_back_and_says_the_turn_was_interrupted() {
    let mut app = saved_session(generating(), None);
    reconnect::begin(&mut app, 1, LEFT);
    reconnect::resumed(&mut app, &stub());
    assert!(!app.server_closed);
    assert!(!app.view.command_loading);
    assert!(app.session.startup_error.is_none());
    assert!(app.reconnect.interrupted.is_none());
    assert!(!matches!(app.session.status, Status::Failed));
    let text = transcript_text(&mut app);
    assert!(text.contains(reconnect::RECONNECTED));
    assert!(text.contains(reconnect::TURN_INTERRUPTED));

    let mut app = saved_session(Status::Ready, None);
    reconnect::begin(&mut app, 1, LEFT);
    reconnect::resumed(&mut app, &stub());
    assert!(matches!(app.session.status, Status::Ready));
    assert!(!transcript_text(&mut app).contains(reconnect::TURN_INTERRUPTED));
}

#[test]
fn giving_up_shows_the_crash_notice_and_the_resume_command() {
    let mut app = saved_session(Status::Ready, None);
    reconnect::begin(&mut app, 1, LEFT);
    reconnect::gave_up(&mut app, "no app server answered");
    assert!(matches!(app.session.status, Status::Failed));
    assert!(app.server_closed);
    assert!(!app.view.command_loading);
    let text = transcript_text(&mut app);
    assert!(text.contains("App server closed unexpectedly"));
    assert!(text.contains("no app server answered"));
    assert!(text.contains(&format!("vibe --resume {SESSION}")));
    assert!(app
        .exit_message
        .as_deref()
        .is_some_and(|message| message.contains(SESSION)));
    assert_eq!(app.reconnect.deadline(Instant::now(), LEFT), None);
}

#[tokio::test]
async fn a_loss_after_the_window_ran_out_gives_up_with_the_resume_command() {
    let mut app = saved_session(Status::Ready, None);
    let now = Instant::now();
    let span = window(STUCK_AFTER) * 2;
    let opened = now.checked_sub(span + Duration::from_secs(5)).unwrap();
    assert!(app.reconnect.deadline(opened, span).is_some());
    app.reconnect
        .landed(now.checked_sub(Duration::from_secs(10)).unwrap());
    let (ours, _theirs) = tokio::io::duplex(1 << 16);
    let (client, mut notifications, _crash) = Client::over_stream(ours);
    let lost = reconnect::Lost {
        deferred: &mut None,
        notifications: &mut notifications,
    };
    let (running, redraw) = reconnect::on_close(&mut app, &client, &launch(), true, lost);
    assert!(running.is_none());
    assert!(redraw);
    assert!(app.server_closed);
    let text = transcript_text(&mut app);
    assert!(
        text.contains("Could not reconnect to the app server"),
        "{text}"
    );
    assert!(text.contains(&format!("vibe --resume {SESSION}")), "{text}");
    assert!(app
        .exit_message
        .as_deref()
        .is_some_and(|message| message.contains(SESSION)));
    assert_eq!(
        app.reconnect.deadline(now + STABLE_AFTER * 3, span),
        None,
        "later losses stay given up"
    );
}

#[tokio::test]
async fn a_notification_held_back_before_the_crash_is_dropped_with_the_connection() {
    let mut app = saved_session(Status::Ready, None);
    let (ours, _theirs) = tokio::io::duplex(1 << 16);
    let (client, mut notifications, _crash) = Client::over_stream(ours);
    let mut deferred = Some(Notification {
        method: "callback/approval".into(),
        params: json!({"callbackId": "held"}),
    });
    let lost = reconnect::Lost {
        deferred: &mut deferred,
        notifications: &mut notifications,
    };
    let (running, _) = reconnect::on_close(&mut app, &client, &launch(), true, lost);
    assert!(running.is_some());
    drop(running);
    assert!(deferred.is_none(), "it was asked on the lost connection");
}

#[tokio::test]
async fn notifications_still_queued_on_the_lost_connection_are_dropped_with_it() {
    let mut app = saved_session(Status::Ready, None);
    let (ours, mut theirs) = tokio::io::duplex(1 << 16);
    let (client, mut notifications, mut crash) = Client::over_stream(ours);
    theirs
        .write_all(
            b"{\"jsonrpc\":\"2.0\",\"method\":\"callback/approval\",\"params\":{\"callbackId\":\"queued\"}}\n",
        )
        .await
        .unwrap();
    drop(theirs);
    crash.changed().await.unwrap();
    let lost = reconnect::Lost {
        deferred: &mut None,
        notifications: &mut notifications,
    };
    let (running, _) = reconnect::on_close(&mut app, &client, &launch(), true, lost);
    assert!(running.is_some());
    drop(running);
    assert!(app.session.status == Status::Failed);
    let left = notifications.recv().await;
    assert!(
        left.is_none(),
        "{:?} was queued on the lost connection",
        left.map(|notification| notification.method)
    );
}

#[tokio::test]
async fn the_client_remembers_a_server_closing_before_the_end_of_stream() {
    let (ours, mut theirs) = tokio::io::duplex(1 << 16);
    let (client, _notifications, mut crash) = Client::over_stream(ours);
    theirs
        .write_all(b"{\"jsonrpc\":\"2.0\",\"method\":\"server/closing\",\"params\":{\"reason\":\"stop\"}}\n")
        .await
        .unwrap();
    drop(theirs);
    crash.changed().await.unwrap();
    assert!(*crash.borrow());
    assert_eq!(client.closing_reason().as_deref(), Some("stop"));

    let (ours, mut theirs) = tokio::io::duplex(1 << 16);
    let (client, _notifications, mut crash) = Client::over_stream(ours);
    theirs
        .write_all(b"{\"jsonrpc\":\"2.0\",\"method\":\"server/clos")
        .await
        .unwrap();
    drop(theirs);
    crash.changed().await.unwrap();
    assert!(*crash.borrow());
    assert_eq!(
        client.closing_reason(),
        None,
        "a truncated closing is a crash"
    );

    let (ours, theirs) = tokio::io::duplex(1 << 16);
    let (client, _notifications, mut crash) = Client::over_stream(ours);
    drop(theirs);
    crash.changed().await.unwrap();
    assert_eq!(client.closing_reason(), None, "a crash sends no closing");
}
