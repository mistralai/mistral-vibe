//! Conversations navigation mode tests share: a painted session, a worked turn, and Ctrl+X onto it.

use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::session_nav::{self, Kind};

use crate::support::{ctrl, message, redraw, send_key, session_state};

pub fn bash(id: &str, output: &str) -> Value {
    json!({
        "id": id, "type": "effect", "generationStatus": "completed",
        "detail": {"kind": "shell", "toolName": "bash", "input": {"command": "ls"}},
        "state": {"status": "completed", "output": {"stdout": output, "returncode": 0}},
    })
}

/// A ready session holding `history`, painted once so navigation mode knows its items.
pub fn conversation(history: Vec<Value>, collapse: bool) -> App {
    let mut app = App::default();
    app.view.collapse_turn_details = collapse;
    app.view
        .transcript
        .load_snapshot(&session_state("s", history));
    app.session.session_id = Some("s".into());
    app.session.cwd = Some("/tmp/project".into());
    app.session.startup_config.active_model = "mistral-medium-3.5[high]".into();
    app.set_status(Status::Ready);
    redraw(&mut app);
    app
}

pub fn worked_turn() -> Vec<Value> {
    vec![
        message("u1", "user", "fix it"),
        message("a1", "assistant", "Looking."),
        bash("t1", "a.txt"),
        bash("t2", "b.txt"),
        message("a2", "assistant", "# Done\n\nIt **works**."),
    ]
}

/// Ctrl+X, then the frame that lists the items the cursor walks.
pub fn navigate(app: &mut App) {
    send_key(app, ctrl('x'));
    redraw(app);
}

pub fn cursor(app: &App) -> Option<(String, Kind)> {
    session_nav::current(app).map(|item| (item.key.clone(), item.kind))
}
