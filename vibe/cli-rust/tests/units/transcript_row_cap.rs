//! A transcript taller than 65,535 rows still shows its last reply at the bottom.

use std::sync::Arc;

use serde_json::{json, Value};
use vibe_rs::app::App;
use vibe_rs::selection::{region, RegionId, ScrollTarget};
use vibe_rs::server::{method, Client};

use crate::support::{message, redraw, rows};

/// A reply of 60 short paragraphs tagged `tag`, about 120 rows.
fn tall_body(tag: &str) -> String {
    (0..60)
        .map(|i| format!("{tag} p{i}"))
        .collect::<Vec<_>>()
        .join("\n\n")
}

/// A resumed session of `count` tall replies, then a short one, with older history before it.
fn resumed(count: usize) -> App {
    let mut history: Vec<_> = (0..count)
        .map(|i| message(&format!("m{i}"), "assistant", &tall_body(&format!("m{i}"))))
        .collect();
    history.push(message("last", "assistant", "THE-LAST-REPLY"));
    let state = json!({"eventId": 1, "session": {"id": "s"}, "historyBeforeCursor": "m0",
        "history": history});
    let mut app = App::default();
    app.view
        .transcript
        .load_snapshot(&serde_json::from_value(state).unwrap());
    app.session.session_id = Some("s".into());
    app
}

#[test]
fn the_last_reply_shows_past_65535_rows() {
    let mut app = resumed(600);
    let screen = rows(&redraw(&mut app)).join("\n");
    assert!(
        app.view.last_total < u16::MAX,
        "the document height saturated"
    );
    assert!(screen.contains("THE-LAST-REPLY"), "{screen}");
}

/// The transcript rows of a frame, without the scrollbar column.
fn transcript_rows(app: &mut App) -> Vec<String> {
    rows(&redraw(app))[..12]
        .iter()
        .map(|row| row.chars().take(70).collect())
        .collect()
}

/// A transcript selection over screen rows 2 to 5, in document rows.
fn select_rows(app: &mut App) {
    let top = app.view.selection_region.top;
    app.selection.region = Some(vibe_rs::app::Selection {
        owner: RegionId::Main,
        anchor: (0, 2 - top),
        head: (69, 5 - top),
        pending_copy: false,
        edge_scroll: 0,
        scroll_target: ScrollTarget::Transcript,
        table_cell: None,
        lines: None,
        text: String::new(),
    });
}

#[test]
fn a_trim_keeps_a_scrolled_up_viewport_and_its_selection_on_their_rows() {
    let mut app = resumed(600);
    redraw(&mut app);
    (app.view.scroll, app.view.scroll_target) = (300, 300);
    let before = transcript_rows(&mut app);
    select_rows(&mut app);
    let selected = region::extract_document(&app).unwrap();
    let trimmed = app.view.transcript_cache.trimmed();
    app.view
        .transcript
        .add(&json!({"entry": message("new", "assistant", &tall_body("new"))}));
    let after = transcript_rows(&mut app);
    assert!(app.view.transcript_cache.trimmed() > trimmed, "no trim");
    assert_eq!(before, after);
    assert!(selected.contains("m597"), "{selected}");
    assert_eq!(region::extract_document(&app).unwrap(), selected);
}

#[test]
fn history_streaming_in_above_a_trim_keeps_a_selection_on_its_text() {
    let mut app = resumed(600);
    let entries = app.view.transcript.entry_count();
    app.view.transcript_cache.start_history(entries);
    while app.view.transcript_cache.trimmed() == 0 {
        app.view
            .transcript_cache
            .advance_history(&app.view.transcript);
        redraw(&mut app);
    }
    select_rows(&mut app);
    let selected = region::extract_document(&app).unwrap();
    let trimmed = app.view.transcript_cache.trimmed();
    app.view
        .transcript_cache
        .advance_history(&app.view.transcript);
    redraw(&mut app);
    assert!(app.view.transcript_cache.preparing_history());
    assert!(app.view.transcript_cache.trimmed() > trimmed, "no trim");
    assert_eq!(region::extract_document(&app).unwrap(), selected);
}

/// Whether scrolling `app` to the top asks the server for an older history page.
async fn pages_older_history_at_the_top(mut app: App) -> bool {
    let (client, mut frames) = Client::stub_silent();
    let (tx, _rx) = tokio::sync::mpsc::channel(4);
    app.events = Some(tx);
    redraw(&mut app);
    app.view.scroll = u16::MAX;
    app.view.scroll_target = u16::MAX;
    redraw(&mut app);
    assert!(app.view.at_top);
    vibe_rs::older_history::load_older_history_page(&mut app, &Arc::new(client));
    vibe_rs::clock::sleep_real(std::time::Duration::from_millis(50)).await;
    std::iter::from_fn(|| frames.try_recv().ok())
        .any(|frame: Value| frame["method"] == method::SESSION_HISTORY_LIST)
}

#[tokio::test]
async fn a_trimmed_transcript_pages_no_older_history() {
    assert!(pages_older_history_at_the_top(resumed(2)).await, "control");
    assert!(!pages_older_history_at_the_top(resumed(600)).await);
}
