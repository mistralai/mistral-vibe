//! Keys that walk back past a resumed session's loaded history page older history in: Up in navigation mode, and rewind.

use std::sync::Arc;

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::server::{method, Client};
use vibe_rs::session_nav;
use vibe_rs::transcript::HistoryCursor;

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
