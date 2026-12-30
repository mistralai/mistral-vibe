//! Prompt-queue requests and the ADR-0013 selection state machine.

use std::sync::Arc;

use serde_json::json;
use vibe_rs::app::{App, Severity, Status};
use vibe_rs::message_queue::{self as mq, QueueController, QueueItem};
use vibe_rs::server::{Client, HistoryEntry, ImageAttachment, ImageSource, MessageContent};

use crate::common::entries::user;
use crate::support::wired::generating;
use crate::support::{queued, session_state, stub, with_status};

fn generating_app() -> App {
    let mut app = with_status(generating());
    app.session.session_id = Some("sess".into());
    app
}

fn item(id: &str, text: &str, queue_item_id: Option<&str>) -> QueueItem {
    QueueItem {
        queue_item_id: queue_item_id.map(str::to_owned),
        sent: queue_item_id.is_some(),
        ever_sent: queue_item_id.is_some(),
        ..queued(id, text)
    }
}

fn mount(app: &mut App, id: &str, text: &str, pending: bool) {
    let entry = user(id, text).completed().local().set("pending", pending);
    app.view.transcript.add(&entry.wrapped());
}

#[tokio::test]
async fn enqueue_when_busy_mounts_a_pending_prompt() {
    let mut app = generating_app();
    mq::enqueue_prompt(&mut app, &stub(), "run tests".to_owned());

    assert_eq!(app.queue.len(), 1);
    assert_eq!(app.queue.items[0].prompt.text, "run tests");
    assert!(app.queue.items[0].sent);
    assert!(app.view.transcript.entry(0).expect("mounted").pending);
}

#[tokio::test]
async fn busy_time_prompts_each_get_their_own_server_item() {
    let mut app = generating_app();
    let client = stub();
    mq::enqueue_prompt(&mut app, &client, "one".to_owned());
    mq::enqueue_prompt(&mut app, &client, "two".to_owned());

    for item in &app.queue.items {
        assert_eq!(item.server_message_id, item.message_id);
    }
    assert!(app.queue.items[0].sent, "the first is enqueued on its own");
    assert!(
        !app.queue.items[1].sent,
        "the second waits for the first's answer"
    );
    assert_ne!(app.queue.items[1].message_id, app.queue.items[0].message_id);
}

#[tokio::test]
async fn enqueue_when_ready_starts_optimistically() {
    let mut app = App::default();
    app.session.session_id = Some("sess".into());
    app.session.status = Status::Ready;
    mq::enqueue_prompt(&mut app, &stub(), "hello".to_owned());

    let entry = app.view.transcript.entry(0).expect("mounted");
    assert!(!entry.pending);
    assert!(matches!(app.session.status, Status::Generating { .. }));
    assert!(app.queue.items[0].sent);
}

#[tokio::test]
async fn flush_pending_sends_prompts_held_during_startup() {
    let mut app = App::default();
    app.session.session_id = Some("sess".into());
    app.session.status = Status::Starting;
    let client = stub();
    mq::enqueue_prompt(&mut app, &client, "held".to_owned());
    assert!(!app.queue.items[0].sent, "dispatch holds on Starting");

    app.session.status = Status::Ready;
    mq::flush_pending(&mut app, &client);
    assert!(app.queue.items[0].sent);
}

#[test]
fn pop_last_removes_the_newest_prompt() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None), item("b", "second", None)];
    mount(&mut app, "a", "first", true);
    mount(&mut app, "b", "second", true);

    assert!(mq::pop_last(&mut app, &stub()));
    assert_eq!(app.queue.len(), 1);
    assert_eq!(app.queue.items[0].message_id, "a");
    assert!(!app.view.transcript.contains("b"), "b left the transcript");

    assert!(mq::pop_last(&mut app, &stub()), "a pops too");
    assert!(!mq::pop_last(&mut app, &stub()));
    assert!(app.queue.is_empty());
}

#[test]
fn pop_last_leaves_a_first_prompt_shown_as_sent() {
    // An idle session's first prompt shows as sent before its turn starts, so Ctrl+C skips it.
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None)];
    mount(&mut app, "a", "first", false);
    app.queue.items[0].replacing = true;

    assert!(!mq::has_removable(&app));
    assert!(!mq::pop_last(&mut app, &stub()));
    assert_eq!(app.queue.len(), 1);
}

#[test]
fn interrupting_an_unstarted_turn_waits_for_it_unless_its_prompt_is_rejected() {
    let client = stub();
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None)];
    mount(&mut app, "a", "first", false);

    vibe_rs::commands::submission::interrupt_turn(&mut app, &client);
    assert!(
        app.queue.cancelled.is_some(),
        "no turn id yet: interrupt on start"
    );
    assert!(matches!(app.session.status, Status::Ready));

    let rejected = mq::QueueEvent::Rejected {
        message_id: "a".into(),
        error: None,
    };
    mq::apply_event(&mut app, &client, rejected);
    assert!(
        app.queue.cancelled.is_none(),
        "no turn will start for a rejected prompt"
    );
}

#[test]
fn a_rejected_interrupted_prompt_leaves_the_prompts_queued_after_it_alone() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None), item("b", "second", Some("qb"))];
    app.queue.cancelled = Some(mq::Cancel::Prompt("a".into()));

    let rejected = mq::QueueEvent::Rejected {
        message_id: "a".into(),
        error: None,
    };
    mq::apply_event(&mut app, &stub(), rejected);

    assert_eq!(app.queue.len(), 1);
    assert!(
        app.queue.cancelled.is_none(),
        "b must not inherit a's interrupt"
    );
}

#[test]
fn an_unqueued_turn_like_retry_is_interrupted_once_it_starts_and_marked_once() {
    let client = stub();
    let mut app = generating_app();
    let submission = vibe_rs::commands::submission::interrupt_turn;

    submission(&mut app, &client);
    let marked = app.view.transcript.revision();
    assert!(
        app.queue.cancelled.is_some(),
        "retry turns have no queue item"
    );

    app.session.status = Status::Generating {
        since: vibe_rs::clock::now(),
    };
    submission(&mut app, &client);
    assert_eq!(app.view.transcript.revision(), marked, "no second marker");
    assert!(matches!(app.session.status, Status::Ready));
}

#[test]
fn an_unstarted_interrupt_waits_for_exactly_its_own_turn() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", Some("qa"))];
    app.queue.items[0].ever_sent = true;
    vibe_rs::commands::submission::interrupt_turn(&mut app, &stub());
    assert!(matches!(app.session.status, Status::Ready));
    assert!(
        !mq::runs_next(&app),
        "the interrupted prompt keeps no one busy"
    );

    assert!(
        mq::take_cancel(&mut app, Some("qa"), false),
        "however late it starts"
    );
    assert!(!mq::take_cancel(&mut app, Some("qa"), false), "taken once");

    app.queue.cancelled = Some(mq::Cancel::Prompt("qa".into()));
    assert!(
        !mq::take_cancel(&mut app, Some("qb"), false),
        "another prompt's turn is never interrupted"
    );
    assert!(app.queue.cancelled.is_none());
}

/// The server takes the interrupted head off the queue just before its `turn/started`: the interrupt still waits for it.
#[tokio::test]
async fn an_interrupted_head_leaving_the_queue_is_still_interrupted_when_it_starts() {
    let client = stub();
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", Some("qa"))];
    vibe_rs::commands::submission::interrupt_turn(&mut app, &client);

    mq::sync(&mut app, &client, &json!({"paused": false, "items": []}));

    assert!(
        matches!(app.session.status, Status::Ready),
        "Esc stays idle"
    );
    assert!(mq::take_cancel(&mut app, Some("qa"), false));
}

/// A snapshot that names the interrupted prompt's queue item before its enqueue answer keeps the interrupt on it.
#[tokio::test]
async fn an_interrupt_before_the_enqueue_answer_survives_a_snapshot_naming_the_item() {
    let client = stub();
    let mut app = generating_app();
    app.queue.items = vec![QueueItem {
        queue_item_id: None,
        sent: true,
        ..queued("a", "first")
    }];
    vibe_rs::commands::submission::interrupt_turn(&mut app, &client);

    let item = json!({"id": "qa", "entries": [{
        "role": "user", "entryId": "a", "content": [{"type": "text", "text": "first"}]
    }]});
    mq::sync(
        &mut app,
        &client,
        &json!({"paused": false, "items": [item]}),
    );

    assert!(mq::take_cancel(&mut app, Some("qa"), false));
}

#[tokio::test]
async fn a_prompt_never_merges_into_an_interrupted_turn() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", Some("qa"))];
    mount(&mut app, "a", "first", false);
    app.queue.cancelled = Some(mq::Cancel::Prompt("qa".into()));

    mq::enqueue_prompt(&mut app, &stub(), "second".to_owned());

    assert_eq!(app.queue.len(), 2);
    assert_ne!(app.queue.items[1].server_message_id, "a");
}

#[test]
fn pop_last_swallows_ctrl_c_while_a_queued_prompt_is_saving() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None)];
    mount(&mut app, "a", "first", true);
    app.queue.items[0].replacing = true;

    assert!(mq::pop_last(&mut app, &stub()));
    assert_eq!(app.queue.len(), 1);
}

#[test]
fn remove_selected_drops_the_highlighted_prompt() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None), item("b", "second", None)];
    app.queue.selected = Some("b".into());

    mq::remove_selected(&mut app, &stub());
    assert_eq!(app.queue.len(), 1);
    assert_eq!(app.queue.items[0].message_id, "a");
}

#[test]
fn replace_selected_rewrites_an_unsent_prompt_in_place() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None)];
    let mut unsent = item("b", "second", None);
    unsent.sent = false;
    app.queue.items.push(unsent);
    app.queue.selected = Some("b".into());

    mq::replace_selected(&mut app, &stub(), "edited".to_owned());
    assert_eq!(app.queue.len(), 2, "no new prompt is created");
    assert_eq!(app.queue.items[1].prompt.text, "edited");
    assert_eq!(app.queue.items[1].message_id, "b");
}

#[tokio::test]
async fn replace_selected_copies_when_the_prompt_already_left() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None)];
    app.queue.selected = Some("consumed".into());

    mq::replace_selected(&mut app, &stub(), "edited".to_owned());
    assert_eq!(app.queue.len(), 2, "the edit is copied into a new prompt");
    assert_eq!(app.queue.items[0].prompt.text, "first");
    assert_eq!(app.queue.items[1].prompt.text, "edited");
}

#[tokio::test]
async fn resume_releases_a_paused_queue() {
    let mut app = generating_app();
    app.queue.paused = true;

    mq::resume(&mut app, &stub());
    assert!(!app.queue.paused);
}

#[test]
fn is_available_gates_on_status_and_a_non_empty_queue() {
    let mut app = with_status(Status::Ready);
    app.queue.items = vec![item("a", "first", None)];
    assert!(
        !mq::is_available(&app),
        "an unpaused Ready never opens queue mode"
    );
    app.session.status = Status::Generating {
        since: vibe_rs::clock::now(),
    };
    assert!(mq::is_available(&app));
    app.queue.clear();
    assert!(!mq::is_available(&app), "no prompts, no queue mode");

    app.queue.items = vec![item("a", "first", None)];
    app.session.status = Status::Starting;
    assert!(mq::is_available(&app));

    app.session.status = Status::Ready;
    app.queue.paused = true;
    assert!(mq::is_available(&app), "a held queue opens on Ready");
    app.session.status = Status::Failed;
    assert!(!mq::is_available(&app), "a failed session never opens it");
}

#[test]
fn enter_selects_the_newest_prompt_and_saves_the_draft() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None), item("b", "second", None)];
    app.chat_input.input = "draft text".into();

    assert!(mq::enter(&mut app));
    assert_eq!(app.queue.selected.as_deref(), Some("b"));
    assert_eq!(app.queue.draft, "draft text");
    assert!(!app.queue.editing);

    assert!(!mq::enter(&mut app), "already open");
    assert!(mq::mode_hints(&app).is_some(), "controls hint appears");
}

#[test]
fn selection_moves_and_clamps_at_the_boundaries() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None), item("b", "second", None)];
    app.chat_input.input = "draft text".into();
    assert!(mq::enter(&mut app));

    mq::select_older(&mut app);
    assert_eq!(app.queue.selected_position(), Some(0));
    mq::select_older(&mut app);
    assert_eq!(
        app.queue.selected_position(),
        Some(0),
        "clamped at the head"
    );

    mq::select_newer(&mut app);
    assert_eq!(app.queue.selected_position(), Some(1));
    mq::select_newer(&mut app);
    assert_eq!(
        app.queue.selected, None,
        "past the newest, queue mode exits"
    );
    assert_eq!(app.chat_input.input, "draft text");
}

#[test]
fn edit_selected_loads_the_text_and_end_edit_clears_it() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "the queued text", None)];
    assert!(mq::enter(&mut app));

    mq::edit_selected(&mut app, &stub());
    assert!(app.queue.editing);
    assert_eq!(app.chat_input.input, "the queued text");
    assert_eq!(app.chat_input.cursor, app.chat_input.input.len());
    assert!(app.queue.selected.is_some(), "still selected while editing");

    mq::end_edit(&mut app, &stub());
    assert!(!app.queue.editing);
    assert!(app.chat_input.input.is_empty());
}

#[test]
fn exit_restores_the_draft_after_plain_selection() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None)];
    app.chat_input.input = "draft text".into();
    assert!(mq::enter(&mut app));

    mq::exit(&mut app);
    assert_eq!(app.queue.selected, None);
    assert!(!app.queue.editing);
    assert_eq!(app.chat_input.input, "draft text");
    assert_eq!(app.chat_input.cursor, 0);
}

#[test]
fn exit_after_editing_clears_the_input() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None)];
    app.chat_input.input = "draft text".into();
    assert!(mq::enter(&mut app));
    mq::edit_selected(&mut app, &stub());

    mq::exit(&mut app);
    assert_eq!(app.queue.selected, None);
    assert!(app.chat_input.input.is_empty());
    assert!(mq::mode_hints(&app).is_none(), "the edit hint is cleared");
}

#[tokio::test]
async fn saving_an_edit_exits_selection_and_restores_the_draft() {
    let mut app = generating_app();
    let client = stub();
    app.chat_input.input = "draft text".into();
    mq::enqueue_prompt(&mut app, &client, "second".to_owned());
    let message_id = app.queue.items[0].message_id.clone();
    mq::apply_event(&mut app, &client, accepted(&message_id, "q2"));
    assert!(mq::enter(&mut app));
    mq::edit_selected(&mut app, &client);

    mq::save_edit(&mut app, &client, "second edited".to_owned().into());
    assert_eq!(app.queue.selected, None);
    assert!(!app.queue.editing);
    assert_eq!(app.queue.items[0].prompt.text, "second edited");
    assert_eq!(app.chat_input.input, "draft text");
    assert!(mq::mode_hints(&app).is_none(), "the edit hint is cleared");
}

#[test]
fn finish_consumed_edit_exits_selection_mode() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None), item("b", "second", None)];
    app.chat_input.input = "draft text".into();
    assert!(mq::enter(&mut app));
    mq::edit_selected(&mut app, &stub());

    mq::remove_selected(&mut app, &stub());
    assert!(mq::confirm_consumed_edit(&mut app));
    assert!(mq::finish_consumed_edit(&mut app));
    assert_eq!(app.queue.selected, None);
    assert!(!app.queue.editing);
    assert_eq!(app.chat_input.input, "draft text");
}

#[test]
fn leaving_a_consumed_edit_keeps_a_held_failure_notice() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None), item("b", "second", None)];
    assert!(mq::enter(&mut app));
    mq::edit_selected(&mut app, &stub());
    mq::remove_selected(&mut app, &stub());
    vibe_rs::notices::inline(&mut app, Severity::Error, "Failed to update queued message");

    mq::end_edit(&mut app, &stub());

    let notice = app
        .overlays
        .notice
        .as_ref()
        .map(|notice| notice.text.as_str());
    assert_eq!(notice, Some("Failed to update queued message"));
}

#[test]
fn finishing_a_consumed_edit_drops_its_hint() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None), item("b", "second", None)];
    assert!(mq::enter(&mut app));
    mq::edit_selected(&mut app, &stub());
    mq::remove_selected(&mut app, &stub());
    assert!(mq::confirm_consumed_edit(&mut app));
    assert!(app.overlays.notice.is_some());

    assert!(mq::finish_consumed_edit(&mut app));

    assert!(app.overlays.notice.is_none());
}

#[test]
fn turn_started_drops_promoted_prompts() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", Some("q1"))];
    let client = stub();

    assert!(mq::turn_started(&mut app, &client, "q1"));
    assert!(app.queue.is_empty());

    assert!(
        !mq::turn_started(&mut app, &client, "unknown"),
        "not queued yet"
    );
}

#[test]
fn sync_adopts_queued_turns_from_the_server_once() {
    let mut app = generating_app();
    let queue = json!({
        "paused": true,
        "items": [{
            "id": "q9",
            "entries": [{
                "role": "user",
                "entryId": "m9",
                "content": [{"type": "text", "text": "resumed prompt"}]
            }]
        }]
    });
    mq::sync(&mut app, &stub(), &queue);
    mq::sync(&mut app, &stub(), &queue);

    assert!(app.queue.paused);
    assert_eq!(app.queue.len(), 1);
    assert_eq!(app.queue.items[0].queue_item_id.as_deref(), Some("q9"));
    assert!(app.queue.items[0].sent);
    assert_eq!(app.view.transcript.entry(0).expect("mounted").id, "m9");
}

#[test]
fn clear_forgets_every_queued_prompt() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", None)];
    app.queue.selected = Some("a".into());
    app.queue.draft = "draft".into();
    app.queue.paused = true;

    app.queue.clear();
    assert!(app.queue.is_empty());
    assert_eq!(app.queue.selected, None);
    assert!(app.queue.draft.is_empty());
    assert!(!app.queue.paused);
}

#[test]
fn queue_positions_resolve_by_message_id() {
    let mut controller = QueueController::default();
    controller.items = vec![item("a", "first", None), item("b", "second", None)];
    assert_eq!(controller.len(), 2);
    assert_eq!(controller.position("b"), Some(1));
    assert_eq!(controller.position("missing"), None);
    controller.selected = Some("missing".into());
    assert_eq!(controller.selected_position(), None);
}

#[tokio::test]
async fn a_server_steer_that_beats_the_enqueue_answer_settles_the_prompt() {
    let mut app = generating_app();
    let client = stub();
    mq::enqueue_prompt(&mut app, &client, "what about the docs?".to_owned());
    let message_id = app.queue.items[0].message_id.clone();
    assert!(app.view.transcript.is_pending(&message_id));
    assert!(app.queue.items[0].queue_item_id.is_none());

    // The server steers the head into a turn that only waits on its own, and
    // its history entry can land before the enqueue answer.
    let steered = mq::steering_history_added(
        &mut app,
        &client,
        &json!({"entry": {
            "id": message_id, "type": "message", "role": "user", "source": "turn_steer",
        }}),
    );
    let late_answer = mq::apply_event(
        &mut app,
        &client,
        mq::QueueEvent::Accepted {
            message_id: message_id.clone(),
            queue_item_id: "q-1".into(),
            session_id: "sess".into(),
            images: Vec::new(),
            mentions: None,
        },
    );

    assert!(steered);
    assert!(app.queue.is_empty());
    assert!(late_answer.is_none());
    assert!(!app.view.transcript.is_pending(&message_id));
}

/// Start `text` on a ready session; returns the app, its client and the prompt's id.
fn sent_prompt(text: &str) -> (App, Arc<Client>, String) {
    let mut app = App::default();
    app.session.session_id = Some("sess".into());
    app.session.status = Status::Ready;
    let client = stub();
    mq::enqueue_prompt(&mut app, &client, text.to_owned());
    let message_id = app.queue.items[0].message_id.clone();
    (app, client, message_id)
}

/// The first row's text and image count, once the server owns it.
fn shown_prompt(app: &App) -> (String, usize) {
    let shown = app.view.transcript.entry(0).expect("mounted");
    assert!(!shown.local);
    let HistoryEntry::Message(message) = shown.entry else {
        panic!("not a message");
    };
    let images = message
        .content
        .iter()
        .filter(|block| matches!(block, MessageContent::Image { .. }))
        .count();
    (message.text("\n"), images)
}

#[tokio::test]
async fn an_acceptance_after_a_live_snapshot_keeps_the_server_text() {
    let (mut app, client, message_id) = sent_prompt("PR watch");
    let echo = || user(&message_id, "PR watch: https://example.test/pull/1").completed();
    app.view.transcript.add(&echo().wrapped());
    let state = session_state("sess", vec![echo().json()]);
    app.view.transcript.load_live_snapshot(&state);

    mq::apply_event(&mut app, &client, accepted(&message_id, "q-1"));

    let text = "PR watch: https://example.test/pull/1".to_owned();
    assert_eq!(shown_prompt(&app), (text, 0));
}

#[tokio::test]
async fn an_acceptance_after_the_echo_still_shows_the_prepared_images() {
    let (mut app, client, message_id) = sent_prompt("look at @shot.png");
    let shot = ImageAttachment {
        source: ImageSource::File {
            path: "/tmp/shot.png".into(),
        },
        alias: "shot.png".into(),
        mime_type: "image/png".into(),
    };
    // The echo carries the image, but the row keeps the client's projection until a snapshot.
    let content = json!([
        {"type": "text", "text": "look at @shot.png"},
        {"type": "image", "attachment": shot.clone()},
    ]);
    let echo = user(&message_id, "look at @shot.png")
        .completed()
        .set("content", content);
    app.view.transcript.add(&echo.wrapped());

    let event = mq::QueueEvent::Accepted {
        message_id: message_id.clone(),
        queue_item_id: "q-1".into(),
        session_id: "sess".into(),
        images: vec![shot],
        mentions: None,
    };
    mq::apply_event(&mut app, &client, event);

    assert_eq!(shown_prompt(&app), ("look at @shot.png".to_owned(), 1));
}

/// Edit a queued prompt to `edited`, then start its turn while the replace is in flight.
fn edited_then_started(edited: &str) -> (App, Arc<Client>, String) {
    let mut app = generating_app();
    let client = stub();
    mq::enqueue_prompt(&mut app, &client, "PR watch".to_owned());
    let message_id = app.queue.items[0].message_id.clone();
    mq::apply_event(&mut app, &client, accepted(&message_id, "q-1"));
    app.queue.selected = Some(message_id.clone());
    mq::replace_selected(&mut app, &client, edited.to_owned());
    assert!(mq::turn_started(&mut app, &client, "q-1"));
    (app, client, message_id)
}

/// The replace answer for `message_id`, landing after the server's echo.
fn replaced(
    app: &App,
    message_id: &str,
    text: &str,
    images: Vec<ImageAttachment>,
) -> mq::QueueEvent {
    mq::QueueEvent::GroupReplaced {
        server_message_id: message_id.into(),
        revision: app.queue.items[0].revision,
        covered: vec![(message_id.into(), text.into(), images, None)],
        delivered: vec![message_id.into()],
        outcome: mq::ReplacementOutcome::Replaced,
    }
}

fn shot() -> ImageAttachment {
    ImageAttachment {
        source: ImageSource::File {
            path: "/tmp/shot.png".into(),
        },
        alias: "shot.png".into(),
        mime_type: "image/png".into(),
    }
}

#[tokio::test]
async fn a_replace_settling_after_a_live_snapshot_keeps_the_server_text() {
    let (mut app, client, message_id) = edited_then_started("PR watch @shot.png");
    let server_text = "PR watch @shot.png: https://example.test/pull/1";
    let echo = || user(&message_id, server_text).completed();
    app.view.transcript.add(&echo().wrapped());
    let state = session_state("sess", vec![echo().json()]);
    app.view.transcript.load_live_snapshot(&state);

    let event = replaced(&app, &message_id, "PR watch @shot.png", vec![shot()]);
    mq::apply_event(&mut app, &client, event);

    assert_eq!(shown_prompt(&app), (server_text.to_owned(), 1));
    assert!(app.queue.is_empty());
}

#[tokio::test]
async fn a_replace_settling_after_the_echo_shows_the_edited_text_and_images() {
    let (mut app, client, message_id) = edited_then_started("look at @shot.png");
    let echo = user(&message_id, "look at @shot.png").completed();
    app.view.transcript.add(&echo.wrapped());

    let event = replaced(&app, &message_id, "look at @shot.png", vec![shot()]);
    mq::apply_event(&mut app, &client, event);

    assert_eq!(shown_prompt(&app), ("look at @shot.png".to_owned(), 1));
}

fn accepted(message_id: &str, queue_item_id: &str) -> mq::QueueEvent {
    mq::QueueEvent::Accepted {
        message_id: message_id.into(),
        queue_item_id: queue_item_id.into(),
        session_id: "sess".into(),
        images: Vec::new(),
        mentions: None,
    }
}

fn queue(items: &[(&str, &str)], paused: bool) -> serde_json::Value {
    let items: Vec<_> = items
        .iter()
        .map(|(id, entry)| json!({"id": id, "entries": [{"role": "user", "entryId": entry, "content": []}]}))
        .collect();
    json!({"paused": paused, "items": items})
}

#[tokio::test]
async fn an_edited_prompt_is_not_promoted() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", Some("qa"))];
    assert!(mq::enter(&mut app));
    mq::edit_selected(&mut app, &stub());
    assert!(app.queue.editing);
    app.set_active_turn(None);

    assert!(
        !mq::runs_next(&app),
        "the server never promotes a held prompt"
    );
}

#[test]
fn a_queue_update_drops_prompts_another_client_removed() {
    let mut app = generating_app();
    app.queue.items = vec![
        item("a", "first", Some("qa")),
        item("b", "second", Some("qb")),
    ];
    mount(&mut app, "a", "first", true);
    mount(&mut app, "b", "second", true);

    mq::sync(&mut app, &stub(), &queue(&[("qa", "a")], false));

    assert_eq!(app.queue.len(), 1);
    assert!(!app.view.transcript.contains("b"), "its row goes too");
}

#[test]
fn a_promoted_head_stays_busy_until_its_turn_starts() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", Some("qa"))];
    app.set_active_turn(None);

    mq::sync(&mut app, &stub(), &queue(&[], false));
    assert_eq!(app.queue.len(), 1, "taken off the queue to start");
    assert!(matches!(app.session.status, Status::Generating { .. }));

    mq::settle_promotion(&mut app, Some("qa"));
    assert!(mq::turn_started(&mut app, &stub(), "qa"));
    assert!(app.queue.is_empty());
}

#[test]
fn a_promotion_another_turn_overtakes_was_a_removal() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", Some("qa"))];
    mount(&mut app, "a", "first", true);
    app.set_active_turn(None);
    mq::sync(&mut app, &stub(), &queue(&[], false));

    mq::settle_promotion(&mut app, Some("qz"));
    assert!(app.queue.is_empty());
    assert!(!app.view.transcript.contains("a"));
}

#[test]
fn a_queue_emptied_while_idle_lands_idle() {
    let mut app = generating_app();
    app.queue.items = vec![item("a", "first", Some("qa"))];
    app.queue.paused = true;
    app.set_active_turn(None);

    mq::sync(&mut app, &stub(), &queue(&[], true));
    assert!(app.queue.is_empty(), "a paused head is never promoted");
    assert!(matches!(app.session.status, Status::Ready));
}

#[tokio::test]
async fn server_auto_steer_keeps_prompt_visible_across_history_and_queue_update() {
    let mut app = generating_app();
    let client = stub();
    mq::enqueue_prompt(&mut app, &client, "what about the docs?".to_owned());
    let message_id = app.queue.items[0].message_id.clone();
    mq::apply_event(&mut app, &client, accepted(&message_id, "q-1"));
    assert!(app.view.transcript.contains(&message_id));
    assert!(app.view.transcript.is_pending(&message_id));

    let entry = json!({
        "entry": {
            "id": message_id,
            "type": "message",
            "role": "user",
            "source": "turn_steer",
            "content": [{"type": "text", "text": "what about the docs?"}],
            "generationStatus": "completed",
        }
    });
    assert!(mq::steering_history_added(&mut app, &client, &entry));
    app.view.transcript.add(&entry);
    mq::sync(&mut app, &client, &queue(&[], false));

    assert!(app.queue.is_empty());
    assert!(app.view.transcript.contains(&message_id));
    assert!(!app.view.transcript.is_pending(&message_id));
}

#[tokio::test]
async fn external_steer_of_non_head_prompt_survives_queue_update() {
    let mut app = generating_app();
    let client = stub();
    app.queue.items = vec![
        item("a", "first", Some("qa")),
        item("b", "second", Some("qb")),
    ];
    mount(&mut app, "a", "first", true);
    mount(&mut app, "b", "second", true);

    let entry = json!({
        "entry": {
            "id": "b",
            "type": "message",
            "role": "user",
            "source": "turn_steer",
            "content": [{"type": "text", "text": "second"}],
            "generationStatus": "completed",
        }
    });
    assert!(mq::steering_history_added(&mut app, &client, &entry));
    app.view.transcript.add(&entry);
    mq::sync(&mut app, &client, &queue(&[("qa", "a")], false));

    assert_eq!(app.queue.len(), 1);
    assert_eq!(app.queue.items[0].message_id, "a");
    assert!(app.view.transcript.contains("b"));
    assert!(!app.view.transcript.is_pending("b"));
}

#[tokio::test]
async fn reconcile_snapshot_settles_server_auto_steered_prompt_without_dropping_it() {
    let mut app = generating_app();
    let client = stub();
    app.queue.items = vec![item("a", "what about the docs?", Some("qa"))];
    mount(&mut app, "a", "what about the docs?", true);

    let state: vibe_rs::server::PublicSessionState = serde_json::from_value(json!({
        "eventId": 10,
        "session": {"id": "sess"},
        "history": [{
            "id": "a",
            "type": "message",
            "role": "user",
            "source": "turn_steer",
            "content": [{"type": "text", "text": "what about the docs?"}],
            "generationStatus": "completed",
        }],
        "turns": [{"id": "turn-1", "status": "in_progress"}],
        "turnQueue": {"paused": false, "items": []},
    }))
    .unwrap();

    mq::reconcile_snapshot(&mut app, &client, &state);

    assert!(app.queue.is_empty());
    assert!(app.view.transcript.contains("a"));
    assert!(!app.view.transcript.is_pending("a"));
}
