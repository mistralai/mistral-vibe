//! Keys around the subagent list and read-only child views: draft keeping, Esc, Ctrl+C warning and quit.

use crossterm::event::KeyCode;
use vibe_rs::app::App;
use vibe_rs::quit_manager::QuitConfirmKey;
use vibe_rs::server::{PublicChildSession, SessionStatus};
use vibe_rs::subagents::{self, Severity, READ_ONLY_MESSAGE};

use crate::support::{ctrl, press, send_key, type_text};

/// A main conversation with one running child listed under the composer.
fn listed() -> App {
    let mut app = App::default();
    app.subagents.replace_child_session(PublicChildSession {
        id: "child".into(),
        name: "explore-1".into(),
        agent_type: "explore".into(),
        status: SessionStatus::Running,
        created_at: 1,
        updated_at: 1,
        ..Default::default()
    });
    subagents::refresh(&mut app);
    app
}

fn read_only_warnings(app: &App) -> Vec<(String, Severity)> {
    let child = app.subagents.transcripts.child("child");
    child.map_or_else(Vec::new, |child| child.local_user_messages.clone())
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
async fn ctrl_c_in_a_child_view_warns_once_then_a_second_ctrl_c_quits() {
    let mut app = listed();
    subagents::show_subagent_chat(&mut app, "child");
    let main_rows = app.view.transcript.lines().count();

    assert!(!send_key(&mut app, ctrl('c')));
    assert_eq!(app.subagents.viewed_subagent_id.as_deref(), Some("child"));
    let warnings = read_only_warnings(&app);
    assert_eq!(warnings.len(), 1);
    assert_eq!(warnings[0].0, READ_ONLY_MESSAGE);
    assert!(warnings[0].1 == Severity::Error);
    assert!(app.quit.is_confirmed(QuitConfirmKey::CtrlC));
    assert_eq!(app.view.transcript.lines().count(), main_rows);

    assert!(send_key(&mut app, ctrl('c')), "the confirmed Ctrl+C quits");
    assert_eq!(read_only_warnings(&app).len(), 1, "no second warning");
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
