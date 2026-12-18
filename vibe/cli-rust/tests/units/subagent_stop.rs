//! Subagent stop hints, in the subagents window and in a child view.

use vibe_rs::app::App;
use vibe_rs::server::{PublicChildSession, SessionStatus};
use vibe_rs::subagents::{self, stop};

fn child(id: &str, status: SessionStatus) -> PublicChildSession {
    PublicChildSession {
        id: id.into(),
        name: id.into(),
        agent_type: "explore".into(),
        status,
        active_turn_id: Some(format!("{id}-turn")),
        ..Default::default()
    }
}

/// `children` listed under the composer, the highlight on the Main row.
fn listed<const N: usize>(children: [PublicChildSession; N]) -> App {
    let mut app = App::default();
    for child in children {
        app.subagents.replace_child_session(child);
    }
    subagents::refresh(&mut app);
    app
}

fn highlight(app: &mut App, id: &str) {
    let rows = &app.subagents.list.rows;
    let row = rows.iter().position(|row| row.id == id).expect("listed");
    app.subagents.list.options.select(row + 1);
}

fn keys(app: &App) -> Vec<&'static str> {
    stop::hints(app).into_iter().map(|(key, _)| key).collect()
}

fn view_keys(app: &App) -> Vec<&'static str> {
    stop::view_hints(app)
        .into_iter()
        .map(|(key, _)| key)
        .collect()
}

#[test]
fn s_shows_on_a_stoppable_highlighted_row_and_a_once_one_subagent_can_be_stopped() {
    assert!(keys(&App::default()).is_empty(), "nothing to stop");
    let mut app = listed([
        child("a", SessionStatus::Idle),
        child("b", SessionStatus::Blocked),
    ]);
    assert_eq!(keys(&app), ["a"], "the Main row has nothing to stop");
    highlight(&mut app, "a");
    assert_eq!(keys(&app), ["a"], "an idle subagent has nothing to stop");
    highlight(&mut app, "b");
    assert_eq!(keys(&app), ["s", "a"], "a waiting subagent can be stopped");
}

#[test]
fn a_child_view_shows_s_on_the_highlighted_row_a_while_any_runs_and_always_esc_back() {
    let mut app = listed([
        child("a", SessionStatus::Running),
        child("b", SessionStatus::Running),
    ]);
    subagents::show_subagent_chat(&mut app, "a");
    assert_eq!(
        view_keys(&app),
        ["s", "a", "Esc"],
        "its own row is highlighted"
    );
    app.subagents.list.options.select(0);
    assert_eq!(
        view_keys(&app),
        ["a", "Esc"],
        "the Main row has nothing to stop"
    );
    highlight(&mut app, "b");
    assert_eq!(view_keys(&app), ["s", "a", "Esc"]);
    for session in &mut app.subagents.sessions {
        session.status = SessionStatus::Idle;
    }
    assert_eq!(view_keys(&app), ["Esc"]);
}

#[test]
fn a_turn_asked_to_stop_offers_no_stop() {
    let mut app = listed([
        child("a", SessionStatus::Running),
        child("b", SessionStatus::Running),
    ]);
    highlight(&mut app, "a");
    let asked = ("a".to_owned(), "a-turn".to_owned());
    app.subagents.stop_requested.insert(asked);
    assert_eq!(keys(&app), ["a"], "a is asked to stop, b can still be");
    app.subagents
        .stop_requested
        .insert(("b".to_owned(), "b-turn".to_owned()));
    assert!(keys(&app).is_empty());
}

#[test]
fn a_stop_asked_for_one_child_leaves_another_child_with_the_same_turn_id_stoppable() {
    let mut shared = [
        child("a", SessionStatus::Running),
        child("b", SessionStatus::Running),
    ];
    for child in &mut shared {
        child.active_turn_id = Some("turn".into());
    }
    let mut app = listed(shared);
    app.subagents
        .stop_requested
        .insert(("a".to_owned(), "turn".to_owned()));
    highlight(&mut app, "b");
    assert_eq!(keys(&app), ["s", "a"], "b can still be stopped");
    highlight(&mut app, "a");
    assert_eq!(keys(&app), ["a"]);
}
