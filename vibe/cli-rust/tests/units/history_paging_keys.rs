//! Keys that walk back past a resumed session's loaded history page older history in: Up in navigation mode, and rewind.

use std::sync::Arc;

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::server::{method, Client};
use vibe_rs::session_nav;
use vibe_rs::transcript::HistoryCursor;

use crate::feedback_support::warnings;
use crate::session_nav_support::{conversation, navigate, worked_turn};
use crate::support::{message, press, redraw};

#[test]
fn up_on_the_oldest_item_scrolls_home_like_scrolling() {
    let mut app = conversation(worked_turn(), false);
    navigate(&mut app);
    let count = app.session_nav.items.len();
    for _ in 1..count {
        press(&mut app, KeyCode::Up);
        redraw(&mut app);
    }
    let oldest = session_nav::current(&app).map(|item| item.key.clone());
    app.view.scroll_target = 0;
    press(&mut app, KeyCode::Up);
    assert_eq!(
        app.view.scroll_target,
        u16::MAX,
        "home, where older pages load"
    );
    assert_eq!(
        session_nav::current(&app).map(|item| item.key.clone()),
        oldest
    );
}

/// A resumed session whose loaded page holds no user message, with more history before it.
fn resumed_without_prompts() -> App {
    let mut app = App::default();
    let state = json!({"eventId": 1, "session": {"id": "s"}, "historyBeforeCursor": "a2",
        "history": [message("a2", "assistant", "Still working.")]});
    app.view
        .transcript
        .load_snapshot(&serde_json::from_value(state).unwrap());
    app.session.session_id = Some("s".into());
    app.set_status(Status::Ready);
    app
}

fn reads(frames: &mut tokio::sync::mpsc::UnboundedReceiver<Value>) -> Vec<Value> {
    std::iter::from_fn(|| frames.try_recv().ok())
        .filter(|frame| frame["method"] == method::SESSION_REWIND_READ)
        .map(|frame| frame["params"]["entryId"].clone())
        .collect()
}

#[tokio::test]
async fn double_escape_with_no_prompt_loaded_pages_back_to_the_last_one() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = resumed_without_prompts();

    vibe_rs::rewind::start(&mut app, &client);
    assert!(app.rewind.older, "it waits on an older page");
    assert_eq!(app.view.scroll_target, u16::MAX);

    let cursor = HistoryCursor {
        session_id: "s".into(),
        before: "a2".into(),
    };
    let page = vec![
        message("u1", "user", "fix it"),
        message("a1", "assistant", "On it."),
    ];
    app.view.transcript.prepend_history(&cursor, page, None);
    vibe_rs::rewind::page_landed(&mut app, &client);
    vibe_rs::clock::sleep_real(std::time::Duration::from_millis(50)).await;
    assert!(!app.rewind.older);
    assert_eq!(reads(&mut frames), [json!("u1")]);
}

#[tokio::test]
async fn a_page_landing_after_the_user_typed_opens_nothing() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = resumed_without_prompts();
    vibe_rs::rewind::start(&mut app, &client);
    app.chat_input.input = "new prompt".into();

    let cursor = HistoryCursor {
        session_id: "s".into(),
        before: "a2".into(),
    };
    let page = vec![message("u1", "user", "fix it")];
    app.view.transcript.prepend_history(&cursor, page, None);
    vibe_rs::rewind::page_landed(&mut app, &client);
    vibe_rs::clock::sleep_real(std::time::Duration::from_millis(50)).await;
    assert!(reads(&mut frames).is_empty());
}

fn land_page(
    app: &mut App,
    client: &Arc<Client>,
    before: &str,
    items: Vec<Value>,
    next: Option<&str>,
) {
    let cursor = HistoryCursor {
        session_id: "s".into(),
        before: before.into(),
    };
    app.view
        .transcript
        .prepend_history(&cursor, items, next.map(str::to_owned));
    vibe_rs::rewind::page_landed(app, client);
}

#[tokio::test]
async fn rewind_command_warns_once_paging_finishes_with_no_prompts() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = resumed_without_prompts();

    vibe_rs::rewind::command(&mut app, &client);
    assert!(app.rewind.older);
    land_page(
        &mut app,
        &client,
        "a2",
        vec![message("a1", "assistant", "No user prompt here.")],
        None,
    );
    vibe_rs::clock::sleep_real(std::time::Duration::from_millis(50)).await;
    assert!(!app.rewind.older);
    assert_eq!(app.view.top_pin, None);
    assert!(reads(&mut frames).is_empty());
    assert_eq!(warnings(&app), ["No message to rewind to."]);
    assert_eq!((app.view.scroll, app.view.scroll_target), (0, 0));

    let mut double_esc = resumed_without_prompts();
    vibe_rs::rewind::start(&mut double_esc, &client);
    land_page(
        &mut double_esc,
        &client,
        "a2",
        vec![message("a1", "assistant", "No user prompt here.")],
        None,
    );
    assert!(!double_esc.rewind.older);
    assert_eq!(double_esc.view.top_pin, None);
    assert!(warnings(&double_esc).is_empty());

    let mut no_history = App::default();
    no_history.set_status(Status::Ready);
    vibe_rs::rewind::command(&mut no_history, &client);
    assert!(!no_history.rewind.older);
    assert_eq!(warnings(&no_history), ["No message to rewind to."]);
}

#[tokio::test]
async fn shell_compact_or_downward_scroll_cancels_rewind_paging() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);

    for (kind, items) in [
        ("shell", vec![message("u1", "user", "fix it")]),
        ("compact", vec![message("a1", "assistant", "No prompt.")]),
        ("scroll_down", vec![message("u1", "user", "fix it")]),
        ("scrollbar_drag", vec![message("u1", "user", "fix it")]),
    ] {
        let mut app = resumed_without_prompts();
        vibe_rs::rewind::command(&mut app, &client);
        match kind {
            "shell" => app
                .session
                .shell_operations
                .push(vibe_rs::commands::shell::ShellOperation::new("shell-1")),
            "compact" => drop(crate::support::compacting(&mut app)),
            "scroll_down" => vibe_rs::mouse::scroll_chat(&mut app, false, 1),
            _ => app.view.top_pin = None,
        }
        land_page(&mut app, &client, "a2", items, None);
        vibe_rs::clock::sleep_real(std::time::Duration::from_millis(50)).await;
        assert!(!app.rewind.older, "{kind} should cancel the wait");
        assert_eq!(app.view.top_pin, None);
        assert!(reads(&mut frames).is_empty(), "{kind} must not open rewind");
        assert!(warnings(&app).is_empty(), "{kind} must not warn empty");
    }
}
