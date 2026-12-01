//! Feedback rows are repeated only where the conversation is hidden, and a repeated refusal stays one row.

use vibe_rs::app::App;
use vibe_rs::notices;

use crate::common::entries::{assistant, msg};
use crate::feedback_support::{notice_text, warnings};

#[test]
fn a_repeated_refusal_stays_one_row() {
    let mut app = App::default();

    notices::refused(&mut app, "This session is open in another Vibe process.");
    notices::refused(&mut app, "This session is open in another Vibe process.");

    assert_eq!(warnings(&app).len(), 1);
}

#[test]
fn a_repeated_refusal_stays_one_row_below_a_queue_and_the_banner() {
    let mut app = App::default();
    for (id, role, extra) in [
        ("queued", "user", "pending"),
        ("banner", "whats_new", "pinnedBottom"),
    ] {
        let entry = msg(id, role, id).completed().local().set(extra, true);
        app.view.transcript.add(&entry.wrapped());
    }

    notices::refused(&mut app, "Wait for the current turn to finish.");
    notices::refused(&mut app, "Wait for the current turn to finish.");

    assert_eq!(warnings(&app).len(), 1);
}

#[test]
fn a_hidden_server_row_below_a_refusal_does_not_split_it() {
    let mut app = App::default();
    notices::refused(&mut app, "Wait for the current turn to finish.");
    let server = assistant("server", "dropped").completed();
    app.view.transcript.add(&server.wrapped());
    app.view.transcript.dismiss("server");

    notices::refused(&mut app, "Wait for the current turn to finish.");

    assert_eq!(
        warnings(&app).len(),
        1,
        "the hidden row is not the last shown one"
    );
}

#[test]
fn a_failure_leaves_the_release_notes_open() {
    let mut app = App::default();
    vibe_rs::release_notes::open(&mut app);

    notices::failed(&mut app, "Failed to switch agent: broken");

    assert!(app.release_notes.open, "focus stays where the user types");
}

#[test]
fn an_approval_over_a_viewed_subagent_shows_the_row_only() {
    let mut app = App::default();
    app.subagents.viewed_subagent_id = Some("child".into());
    app.approval.open = true;

    notices::failed(&mut app, "Failed to answer approval: closed");

    assert_eq!(notice_text(&app), None);
}
