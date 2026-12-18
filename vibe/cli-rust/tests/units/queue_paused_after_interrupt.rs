//! An interrupt leaves queued prompts paused until an empty Enter resumes them.

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::submission;
use vibe_rs::message_queue::{self as mq, QueueItem};
use vibe_rs::server::{notification, HistoryEntry, MessageContent};
use vibe_rs::ui_event::UiEvent;

use crate::common::entries::user;
use crate::support::wired::{generating, Wired};
use crate::support::{message, press, queued, queued_texts, redraw, rows, stub};

const SENT_ID: &str = "u-block";
const QUEUED_ID: &str = "queued-2";

/// A running client-driven turn (like `/retry`) with one follow-up queued behind it.
fn busy(mut wired: Wired) -> Wired {
    let app = &mut wired.app;
    app.session.status = generating();
    app.session.active_turn_id = Some("t-retry".into());
    app.view
        .transcript
        .add(&json!({"entry": message(SENT_ID, "user", "block queue")}));
    app.view.transcript.add(
        &user(QUEUED_ID, "queued prompt")
            .completed()
            .local()
            .set("pending", true)
            .wrapped(),
    );
    app.queue.items.push(QueueItem {
        queue_item_id: Some("q-2".into()),
        ..queued(QUEUED_ID, "queued prompt")
    });
    wired
}

/// The server's answer to the interrupt: the turn ends and the queue is held.
fn server_pauses_after_interrupt(wired: &mut Wired) {
    let turn = json!({"id": "t-retry", "sessionId": "session", "status": "interrupted"});
    wired.notify(
        notification::TURN_COMPLETED,
        json!({"sessionId": "session", "turn": turn}),
    );
    let item = json!({"id": "q-2", "entries": [{
        "role": "user", "entryId": QUEUED_ID,
        "content": [{"type": "text", "text": "queued prompt"}]
    }]});
    wired.notify(
        notification::TURN_QUEUE_UPDATED,
        json!({"sessionId": "session", "queue": {"paused": true, "items": [item]}}),
    );
}

fn paused(wired: Wired) -> Wired {
    let mut wired = busy(wired);
    submission::interrupt_turn(&mut wired.app, &wired.client);
    server_pauses_after_interrupt(&mut wired);
    wired
}

async fn next_request(wired: &mut Wired, method: &str) -> Value {
    loop {
        let frame = wired.next_frame().await;
        if frame["method"] == method {
            return frame;
        }
    }
}

fn user_texts(app: &App) -> Vec<String> {
    app.view
        .transcript
        .lines()
        .filter_map(|line| match line.entry {
            HistoryEntry::Message(message) if message.role == "user" => Some(message.text("\n")),
            _ => None,
        })
        .collect()
}

fn command_errors(app: &App) -> Vec<String> {
    let mut errors = Vec::new();
    for line in app.view.transcript.lines() {
        if let HistoryEntry::Message(message) = line.entry {
            if let (true, Some(MessageContent::Text { text })) =
                (message.role == "command_error", message.content.first())
            {
                errors.push(text.clone());
            }
        }
    }
    errors
}

#[tokio::test]
async fn interrupting_a_client_driven_turn_ends_it_and_leaves_the_follow_up_paused() {
    let mut wired = busy(Wired::ready());

    submission::interrupt_turn(&mut wired.app, &wired.client);

    let interrupt = next_request(&mut wired, "turn/interrupt").await;
    assert_eq!(interrupt["params"]["expectedTurnId"], "t-retry");
    assert!(matches!(wired.app.session.status, Status::Ready));
    server_pauses_after_interrupt(&mut wired);
    let app = &wired.app;
    assert!(app.queue.paused, "the follow-up waits instead of promoting");
    assert_eq!(queued_texts(app), ["queued prompt"]);
    assert!(app.view.transcript.is_pending(QUEUED_ID));
    assert!(matches!(app.session.status, Status::Ready));
}

#[tokio::test]
async fn an_empty_enter_resumes_the_paused_queue() {
    let mut wired = paused(Wired::ready());

    assert!(!wired.submit(""));

    let resume = next_request(&mut wired, "session/turn/queue/resume").await;
    assert_eq!(resume["params"]["sessionId"], "session");
    assert!(!wired.app.queue.paused);
    assert_eq!(
        queued_texts(&wired.app),
        ["queued prompt"],
        "the server promotes it"
    );
}

#[tokio::test]
async fn up_on_a_paused_queue_opens_queue_selection() {
    let mut app = paused(Wired::refusing()).app;

    press(&mut app, KeyCode::Up);

    assert_eq!(app.queue.selected.as_deref(), Some(QUEUED_ID));
    assert!(app.chat_input.full_text().is_empty(), "no history recall");
}

#[tokio::test]
async fn the_paused_header_drops_its_shortcuts_while_queue_mode_rebinds_them() {
    let mut app = paused(Wired::refusing()).app;
    let header = |app: &mut App| {
        rows(&redraw(app))
            .into_iter()
            .find(|row| row.contains("» Queued"))
            .expect("the queue header is drawn")
    };

    assert!(header(&mut app).contains("↑ to edit"));
    press(&mut app, KeyCode::Up);
    assert_eq!(header(&mut app).trim_end(), "» Queued");
    press(&mut app, KeyCode::Esc);
    assert!(header(&mut app).contains("↑ to edit"));
}

#[tokio::test]
async fn saving_an_edit_keeps_the_paused_queue_held() {
    let mut wired = paused(Wired::ready());
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);
    next_request(&mut wired, "session/turn/queue/edit/start").await;
    let Ok(Some(UiEvent::Queue(started))) =
        tokio::time::timeout(std::time::Duration::from_secs(5), wired.events.recv()).await
    else {
        panic!("the edit hold settles");
    };
    mq::apply_event(&mut wired.app, &wired.client, started);

    assert!(!wired.submit(""), "an emptied edit");
    assert!(
        wired.app.queue.paused,
        "an empty Enter while editing never resumes"
    );
    assert!(wired.app.queue.editing);

    assert!(!wired.submit("edited prompt"));

    let save = next_request(&mut wired, "session/turn/queue/edit/save").await;
    assert_eq!(save["params"]["queueItemId"], "q-2");
    assert!(wired.app.queue.paused, "the edit is saved, not sent");
    assert!(wired.app.queue.selected.is_none());
    assert_eq!(queued_texts(&wired.app), ["edited prompt"]);
}

/// Whether the queue is still held after a prompt typed during an edit's replace, paused before or after typing.
async fn held_after_a_deferred_prompt(paused_first: bool) -> bool {
    let wired = Wired::ready();
    let mut wired = if paused_first {
        paused(wired)
    } else {
        busy(wired)
    };
    assert!(mq::enter(&mut wired.app));
    mq::edit_selected(&mut wired.app, &wired.client);
    next_request(&mut wired, "session/turn/queue/edit/start").await;
    let Ok(Some(UiEvent::Queue(started))) =
        tokio::time::timeout(std::time::Duration::from_secs(5), wired.events.recv()).await
    else {
        panic!("the edit hold settles");
    };
    mq::apply_event(&mut wired.app, &wired.client, started);
    assert!(!wired.submit("edited prompt"));
    assert!(!wired.submit("follow-up"));
    if !paused_first {
        submission::interrupt_turn(&mut wired.app, &wired.client);
        server_pauses_after_interrupt(&mut wired);
    }
    assert!(
        wired.app.queue.paused,
        "held while the replace is in flight"
    );
    next_request(&mut wired, "session/turn/queue/edit/save").await;
    let settled =
        tokio::time::timeout(std::time::Duration::from_secs(5), wired.events.recv()).await;
    let Ok(Some(UiEvent::Queue(event))) = settled else {
        panic!("the replace settles");
    };
    mq::apply_event(&mut wired.app, &wired.client, event);
    assert_eq!(queued_texts(&wired.app), ["edited prompt", "follow-up"]);
    wired.app.queue.paused
}

#[tokio::test]
async fn a_prompt_typed_on_a_held_queue_during_an_edit_releases_it_once_it_lands() {
    assert!(!held_after_a_deferred_prompt(true).await);
}

#[tokio::test]
async fn a_prompt_deferred_before_an_interrupt_leaves_the_queue_held() {
    assert!(held_after_a_deferred_prompt(false).await);
}

#[tokio::test]
async fn removing_the_head_of_a_merged_group_hands_the_entry_id_to_the_survivor() {
    let mut wired = busy(Wired::ready());
    wired.app.view.transcript.add(
        &user("queued-3", "survivor")
            .completed()
            .local()
            .set("pending", true)
            .wrapped(),
    );
    wired.app.queue.items.push(QueueItem {
        queue_item_id: Some("q-2".into()),
        server_message_id: QUEUED_ID.into(),
        ..queued("queued-3", "survivor")
    });
    assert!(mq::enter(&mut wired.app));
    mq::select_older(&mut wired.app);

    mq::remove_selected(&mut wired.app, &wired.client);

    let replace = next_request(&mut wired, "session/turn/queue/replace").await;
    let entry = &replace["params"]["entries"][0];
    assert_eq!(entry["entryId"], "queued-3");
    assert_eq!(entry["content"][0]["text"], "survivor");

    // The server promotes the item and echoes the merged entry under the id it was sent.
    let turn =
        json!({"id": "t-2", "sessionId": "session", "status": "running", "queueItemId": "q-2"});
    wired.notify(
        notification::TURN_STARTED,
        json!({"sessionId": "session", "turn": turn}),
    );
    let echo = json!({"id": entry["entryId"], "type": "message", "role": "user",
        "content": [{"type": "text", "text": "survivor"}], "generationStatus": "completed"});
    wired.notify(
        notification::HISTORY_ENTRY_ADDED,
        json!({"sessionId": "session", "entry": echo}),
    );
    assert_eq!(
        user_texts(&wired.app),
        ["block queue", "survivor"],
        "shown once"
    );
}

#[tokio::test]
async fn a_bare_bang_on_a_paused_queue_errors_keeps_the_input_and_does_not_resume() {
    let mut wired = paused(Wired::ready());

    assert!(!wired.submit("!"));

    let app = &wired.app;
    assert_eq!(command_errors(app), ["No command provided after '!'"]);
    assert_eq!(app.chat_input.full_text(), "!", "the input is kept");
    assert!(app.queue.paused, "the queue stays held, no resume is sent");
    assert_eq!(queued_texts(app), ["queued prompt"]);
}

#[tokio::test]
async fn rewind_skips_the_paused_queued_prompt_and_highlights_the_last_sent_one() {
    let mut wired = paused(Wired::ready());

    vibe_rs::rewind::start(&mut wired.app, &wired.client);

    let read = next_request(&mut wired, "session/rewind/read").await;
    assert_eq!(read["params"]["entryId"], SENT_ID);
    let selected =
        tokio::time::timeout(std::time::Duration::from_secs(5), wired.events.recv()).await;
    let Ok(Some(UiEvent::Rewind(selected))) = selected else {
        panic!("selected");
    };
    vibe_rs::rewind::apply_event(&mut wired.app, &wired.client, selected);
    assert_eq!(wired.app.rewind.entry_id.as_deref(), Some(SENT_ID));
}

#[tokio::test]
async fn a_submit_whose_preparation_fails_leaves_no_busy_spinner() {
    let client = stub();
    let (tx, mut rx) = mpsc::channel(1);
    let mut app = App::default();
    app.session.session_id = Some("sess".into());
    app.session.status = Status::Ready;
    app.events = Some(tx);

    let (config_tx, _config_rx) = mpsc::channel(1);
    app.chat_input.load_full_text("please abort".into());
    assert!(!submission::submit(&mut app, &client, &config_tx));
    assert!(matches!(app.session.status, Status::Generating { .. }));

    let rejected = tokio::time::timeout(std::time::Duration::from_secs(5), rx.recv()).await;
    let Ok(Some(UiEvent::Queue(rejected))) = rejected else {
        panic!("the failed preparation is reported");
    };
    mq::apply_event(&mut app, &client, rejected);

    assert!(
        matches!(app.session.status, Status::Ready),
        "no stuck spinner"
    );
    assert!(app.queue.is_empty());
    assert_eq!(command_errors(&app).len(), 1, "the failure is shown once");
}
