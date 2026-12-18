//! Frames painted before the session is ready or while the saved sessions load.

use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::submission;
use vibe_rs::config;
use vibe_rs::event_handler::apply_startup_event;
use vibe_rs::sessions_page::Session;
use vibe_rs::startup::StartupEvent;
use vibe_rs::ui;

use crate::sessions_page_outcomes::{picking, SAVED};
use crate::support::{render, rows, stub};

const WIDTH: u16 = 120;
const HEIGHT: u16 = 30;

fn screen(app: &mut App) -> Vec<String> {
    rows(&render(WIDTH, HEIGHT, |frame| ui::draw(app, frame)))
}

#[test]
fn an_open_page_shows_a_loading_line_until_its_sessions_arrive() {
    let mut app = picking();
    app.sessions_page.sessions.clear();
    vibe_rs::sessions_page::relayout(&mut app);
    assert!(screen(&mut app).join("\n").contains("Loading sessions…"));
    app.sessions_page.loading = false;
    app.sessions_page.sessions = vec![Session {
        id: SAVED.into(),
        title: "Saved implementation".into(),
        ..Session::default()
    }];
    vibe_rs::sessions_page::relayout(&mut app);
    let listed = screen(&mut app).join("\n");
    assert!(!listed.contains("Loading sessions…"));
    assert!(listed.contains("Saved implementation"));
}

#[test]
fn a_failed_session_start_shows_the_error_and_sends_nothing() {
    let client = stub();
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let mut app = App::default();
    let failed = StartupEvent::Failed("session/start failed: session start failed".into());
    apply_startup_event(&mut app, &client, &config_tx, failed);
    assert!(matches!(app.session.status, Status::Failed));
    let text = screen(&mut app).join("\n");
    assert!(
        text.contains("Failed to initialize: session/start failed: session start failed"),
        "fatal error missing:\n{text}"
    );

    app.chat_input.input = "hi".into();
    submission::submit(&mut app, &client, &config_tx);
    assert!(app.queue.is_empty());
    assert!(vibe_rs::commands::waiting::next_command(&app).is_none());
    assert!(matches!(app.session.status, Status::Failed));
}
