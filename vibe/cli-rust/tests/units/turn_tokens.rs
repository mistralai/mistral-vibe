//! The loading line's token count: streamed text estimates the running call, a stats reading bills it.

use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::commands::shell::ShellOperation;
use vibe_rs::turn_tokens::shown;

use crate::support::notify;

fn stats(app: &mut App, completion_tokens: u64) {
    let stats = json!({"sessionCompletionTokens": completion_tokens});
    notify(app, "session/statsUpdated", json!({"stats": stats}));
}

fn append(app: &mut App, path: &str, text: &str) {
    let patch: Value = json!([{"op": "append", "path": path, "value": text}]);
    notify(
        app,
        "history/entryUpdated",
        json!({"entryId": "r1", "patch": patch}),
    );
}

fn started(app: &mut App) {
    notify(
        app,
        "turn/started",
        json!({"turn": {"id": "t1", "status": "running"}}),
    );
}

#[test]
fn streamed_text_estimates_then_billed_tokens_replace_it() {
    let mut app = App::default();
    app.set_status(Status::Ready);
    stats(&mut app, 500);
    started(&mut app);
    assert_eq!(shown(&app), None);

    let opening =
        json!({"id": "r1", "type": "reasoning", "generationStatus": "in_progress", "text": "abcd"});
    notify(&mut app, "history/entryAdded", json!({"entry": opening}));
    assert_eq!(shown(&app), Some(1));

    append(&mut app, "/text", &"a".repeat(6));
    append(&mut app, "/content/0/text", "bcd");
    assert_eq!(shown(&app), Some(4));

    stats(&mut app, 530);
    assert_eq!(shown(&app), Some(30));

    append(&mut app, "/state/outputText", &"x".repeat(400));
    assert_eq!(shown(&app), Some(30));
}

#[test]
fn tokens_follow_the_turn_not_a_parallel_shell_command() {
    let mut app = App::default();
    app.set_status(Status::Ready);
    started(&mut app);
    append(&mut app, "/text", "abcd");
    app.session
        .shell_operations
        .push(vibe_rs::commands::shell::ShellOperation::new("op"));
    assert_eq!(shown(&app), Some(1));

    app.set_status(Status::Ready);
    assert_eq!(shown(&app), None);
}

#[test]
fn a_new_turn_counts_from_zero() {
    let mut app = App::default();
    app.set_status(Status::Ready);
    stats(&mut app, 900);
    started(&mut app);
    append(&mut app, "/text", "abcd");
    assert_eq!(shown(&app), Some(1));

    started(&mut app);
    assert_eq!(shown(&app), None);
}

#[test]
fn a_shell_command_hides_the_count_only_once_it_owns_the_line() {
    let mut app = App::default();
    app.set_status(Status::Ready);
    stats(&mut app, 0);
    started(&mut app);
    append(&mut app, "/text", "abcd");
    app.session
        .shell_operations
        .push(ShellOperation::new("shell-1"));
    assert_eq!(shown(&app), Some(1));

    app.set_status(Status::Ready);
    assert_eq!(shown(&app), None);
}
