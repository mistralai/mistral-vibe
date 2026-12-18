//! `/clear` adopts the replacement session and names the previous one only when it can be resumed.

use vibe_rs::app::{App, QueuedPrompt};
use vibe_rs::commands::clear::{apply_cleared, cleared, in_flight, new_conversation_text};
use vibe_rs::commands::reply::Reply;
use vibe_rs::commands::waiting::{self, Waiting};
use vibe_rs::commands::CommandEvent;
use vibe_rs::server::{PublicSessionState, TokenUsage};

use crate::support::messages;
use crate::support::wired::Wired;

fn replacement() -> PublicSessionState {
    serde_json::from_value(serde_json::json!({
        "eventId": 1,
        "session": {"id": "new-session"},
        "history": [],
    }))
    .unwrap()
}

/// An entry the replaced session sends while the clear is in flight.
fn late_reply() -> serde_json::Value {
    serde_json::json!({
        "sessionId": "session",
        "entry": {
            "id": "late",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "late reply"}],
        },
    })
}

/// The next frame calling `method`, past the other requests sent before it.
async fn next_frame_for(wired: &mut Wired, method: &str) -> serde_json::Value {
    loop {
        let frame = wired.next_frame().await;
        if frame["method"] == method {
            return frame;
        }
    }
}

/// The server confirms the clear in flight, once its operation ends as `reply::apply` ends it.
fn confirmed(wired: &mut Wired, previous_session_id: Option<&str>) {
    end_operation(wired);
    vibe_rs::commands::clear::confirmed(
        &mut wired.app,
        &wired.client,
        &replacement(),
        previous_session_id,
    );
}

/// The server refuses the clear in flight; the seed the composer could not take back.
fn failed(wired: &mut Wired) -> Option<String> {
    end_operation(wired);
    vibe_rs::commands::clear::failed(&mut wired.app, &wired.client)
}

fn end_operation(wired: &mut Wired) {
    if let Some(operation) = wired.app.operation.clone() {
        vibe_rs::operation::finish(&mut wired.app, &operation);
    }
}

async fn next_command(wired: &mut Wired) -> CommandEvent {
    tokio::time::timeout(std::time::Duration::from_secs(5), wired.commands.recv())
        .await
        .expect("the clear answers")
        .expect("an event")
}

#[test]
fn clearing_adopts_the_replacement_session() {
    let result = serde_json::json!({
        "state": {
            "eventId": 1,
            "session": {
                "id": "new-session",
                "tokenUsage": {"inputTokens": 30, "outputTokens": 12, "totalTokens": 42},
            },
            "history": []
        },
    });
    let seed = QueuedPrompt {
        message_id: "rs-1".into(),
        text: "hi".into(),
    };
    let Reply::Cleared { state, seed, .. } = cleared(result, None, Some(seed)) else {
        panic!("expected a cleared event");
    };
    assert_eq!(state.session.id, "new-session");
    assert_eq!(seed.map(|seed| seed.text).as_deref(), Some("hi"));

    let mut app = App::default();
    app.session.session_id = Some("dead-session".into());
    app.session.tokens = (1234, 200000);
    app.subagents.main_tokens = app.session.tokens;
    app.session.active_turn_id = Some("turn-1".into());
    app.session.usage_baseline = Some(TokenUsage {
        input_tokens: 1000,
        output_tokens: 500,
        total_tokens: 0,
    });
    apply_cleared(&mut app, &crate::support::stub(), &state);
    assert_eq!(app.session.session_id.as_deref(), Some("new-session"));
    assert!(app.session.active_turn_id.is_none());
    // The gauge resets instead of waiting for the fresh session's first stats.
    assert_eq!(app.session.tokens, (0, 200000));
    assert_eq!(app.subagents.main_tokens, app.session.tokens);
    // The clear adopt restarts the usage delta from the fresh session.
    assert_eq!(
        app.session.usage_baseline,
        Some(TokenUsage {
            input_tokens: 30,
            output_tokens: 12,
            total_tokens: 42
        })
    );
}

#[test]
fn clearing_hides_the_history_the_server_carries_over() {
    let todo = serde_json::json!({
        "id": "todo-1",
        "type": "effect",
        "detail": {"kind": "todo"},
        "state": {"status": "completed", "output": {"todos": [
            {"id": "1", "content": "Old plan", "status": "in_progress"},
        ]}},
    });
    let checkpoint = serde_json::json!({
        "id": "checkpoint:clear:1",
        "type": "checkpoint",
        "kind": "clear",
        "message": "New conversation started",
    });
    let history = vec![
        crate::support::message("u1", "user", "hi"),
        crate::support::message("a1", "assistant", "hello"),
        todo,
        checkpoint,
        crate::support::message("u2", "user", "next"),
    ];
    let result = serde_json::json!({
        "state": {"eventId": 1, "session": {"id": "new-session"}, "history": history},
    });
    let Reply::Cleared { state, .. } = cleared(result, None, None) else {
        panic!("expected a cleared event");
    };
    let mut app = App::default();
    apply_cleared(&mut app, &crate::support::stub(), &state);
    assert_eq!(messages(&app), vec![("user".to_owned(), "next".to_owned())]);
    assert!(app.todo_tracker.todos().is_empty());
}

#[test]
fn a_response_without_state_is_an_error() {
    assert!(matches!(
        cleared(serde_json::json!({}), None, None),
        Reply::ClearFailed(_)
    ));
}

#[test]
fn a_resumable_previous_session_is_named_with_its_resume_command() {
    assert_eq!(
        new_conversation_text(Some("0123456789abcdef")),
        "New conversation started.\n\nPrevious session: `0123456789abcdef`\n\
         To resume it later, run: `vibe --resume 0123456789abcdef`"
    );
}

#[test]
fn a_fork_and_its_parent_get_distinct_resume_ids() {
    let parent = new_conversation_text(Some("019a5f2e-8c41-7d3a-9b1e-4f6a2c8d0e17"));
    let fork = new_conversation_text(Some("019a6b10-0d22-7e45-9b1e-4f6a2c8d0e17"));
    assert!(parent.ends_with("`vibe --resume 019a5f2e-8c41-7d3a-9b1e-4f6a2c8d0e17`"));
    assert!(fork.ends_with("`vibe --resume 019a6b10-0d22-7e45-9b1e-4f6a2c8d0e17`"));
}

#[test]
fn a_non_resumable_previous_session_is_not_mentioned() {
    assert_eq!(new_conversation_text(None), "New conversation started.");
}

#[test]
fn a_seed_prompt_names_its_pasted_images_by_path() {
    let mut app = App::default();
    let label = app.chat_input.pasted_images.register("/tmp/shot.png", 0);

    let seed = vibe_rs::commands::clear::seed(&app, &format!("/clear describe {label}"));

    assert_eq!(
        seed.map(|seed| seed.text).as_deref(),
        Some("describe @/tmp/shot.png")
    );
    assert!(vibe_rs::commands::clear::seed(&app, "/clear").is_none());
    assert!(vibe_rs::commands::clear::seed(&app, "/clear   ").is_none());
}

#[tokio::test]
async fn a_failed_clear_leaves_the_context_gauge_alone() {
    let mut wired = Wired::refusing();
    wired.app.session.tokens = (12_500, 200_000);
    wired.app.subagents.main_tokens = wired.app.session.tokens;

    wired.submit("/clear");
    let event = next_command(&mut wired).await;

    let CommandEvent::Operation { operation, reply } = event else {
        panic!("expected the clear's reply");
    };
    assert!(
        matches!(&reply, Reply::ClearFailed(text) if text.starts_with("Failed to clear history")),
        "the stub rejects the clear"
    );
    vibe_rs::commands::reply::apply(&mut wired.app, &wired.client, operation, reply);
    assert!(wired.app.operation.is_none(), "the failed clear ends");
    assert_eq!(wired.app.session.session_id.as_deref(), Some("session"));
    assert_eq!(wired.app.session.tokens, (12_500, 200_000));
    assert_eq!(wired.app.subagents.main_tokens, wired.app.session.tokens);
}

#[tokio::test]
async fn the_conversation_clears_before_the_server_answers() {
    let mut wired = Wired::ready();
    wired.app.view.transcript.add(&serde_json::json!({"entry": {
        "id": "m1",
        "type": "message",
        "role": "user",
        "content": [{"type": "text", "text": "hi"}],
    }}));

    wired.submit("/clear");

    assert!(in_flight(&wired.app));
    assert!(wired.app.view.command_loading, "the loader shows the wait");
    assert_eq!(
        messages(&wired.app),
        [(
            "command_status".to_owned(),
            "New conversation started.".to_owned()
        )]
    );
}

#[tokio::test]
async fn a_refused_clear_reads_the_kept_session_again() {
    let mut wired = Wired::ready();
    wired.app.view.transcript.add(&serde_json::json!({"entry": {
        "id": "m1",
        "type": "message",
        "role": "user",
        "content": [{"type": "text", "text": "hi"}],
    }}));
    wired.submit("/clear");
    wired.notify("history/entryAdded", late_reply());
    assert_eq!(
        wired.sent_methods().await,
        ["session/log/read", "session/history/clear"]
    );

    failed(&mut wired);

    assert!(!in_flight(&wired.app));
    assert!(!wired.app.view.command_loading);
    assert_eq!(
        messages(&wired.app),
        [("user".to_owned(), "hi".to_owned())],
        "the kept conversation shows until the read lands, and if it fails"
    );
    let read = next_frame_for(&mut wired, "session/read").await;
    assert_eq!(read["params"]["sessionId"], "session");
}

#[tokio::test]
async fn a_prompt_typed_during_the_clear_goes_to_the_new_session() {
    let mut wired = Wired::ready();
    wired.submit("/clear");
    assert_eq!(wired.next_method().await, "session/log/read");

    wired.submit("hello again");
    assert!(
        wired.app.chat_input.submitted_text().is_empty(),
        "the prompt is held"
    );
    assert_eq!(wired.next_method().await, "session/history/clear");
    assert_eq!(
        wired.sent_methods().await,
        Vec::<String>::new(),
        "nothing reaches the session being replaced"
    );

    confirmed(&mut wired, Some("0123456789abcdef"));
    assert!(!wired.app.view.command_loading);

    for method in ["workspace/prompt/prepare", "session/turn/enqueue"] {
        let frame = wired.next_frame().await;
        assert_eq!(frame["method"], method);
        assert_eq!(frame["params"]["sessionId"], "new-session");
    }
    assert_eq!(
        messages(&wired.app)[0],
        (
            "command_status".to_owned(),
            new_conversation_text(Some("0123456789abcdef"))
        )
    );
}

#[tokio::test]
async fn a_command_typed_during_the_clear_runs_once_it_lands() {
    let mut wired = Wired::ready();
    wired.submit("/clear");

    wired.submit("/status");
    assert_eq!(wired.app.waiting, [Waiting::Command("/status".into())]);
    assert!(!waiting::flush(
        &mut wired.app,
        &wired.client,
        &wired.config_tx
    ));

    confirmed(&mut wired, None);
    assert!(waiting::flush(
        &mut wired.app,
        &wired.client,
        &wired.config_tx
    ));
    assert!(wired.app.waiting.is_empty());
}

#[tokio::test]
async fn a_prompt_typed_during_a_refused_clear_goes_to_the_session_still_shown() {
    let mut wired = Wired::ready();
    wired.submit("/clear");
    wired.submit("hello again");
    assert_eq!(
        wired.sent_methods().await,
        ["session/log/read", "session/history/clear"]
    );

    failed(&mut wired);

    for method in ["workspace/prompt/prepare", "session/turn/enqueue"] {
        let frame = next_frame_for(&mut wired, method).await;
        assert_eq!(frame["params"]["sessionId"], "session");
    }
}

#[tokio::test]
async fn a_second_prompt_during_the_clear_stays_in_the_composer() {
    let mut wired = Wired::ready();
    wired.submit("/clear");
    wired.submit("first");

    wired.submit("second");

    assert_eq!(wired.app.chat_input.submitted_text(), "second");
}

#[tokio::test]
async fn a_refused_clear_puts_its_seed_prompt_back_in_the_composer() {
    let mut wired = Wired::refusing();
    wired.submit("/clear fix the tests");
    wired.submit("another prompt");
    assert_eq!(
        wired.app.chat_input.submitted_text(),
        "another prompt",
        "a prompt waits for the seed turn"
    );
    wired.app.chat_input.load_full_text(String::new());

    assert!(matches!(
        next_command(&mut wired).await,
        CommandEvent::Operation {
            reply: Reply::ClearFailed(_),
            ..
        }
    ));
    assert_eq!(failed(&mut wired), None);

    assert_eq!(wired.app.chat_input.submitted_text(), "fix the tests");
}

#[tokio::test]
async fn a_refused_clear_hands_back_a_seed_the_busy_composer_cannot_take() {
    let mut wired = Wired::refusing();
    wired.submit("/clear fix the tests");
    wired.submit("another prompt");

    assert!(matches!(
        next_command(&mut wired).await,
        CommandEvent::Operation {
            reply: Reply::ClearFailed(_),
            ..
        }
    ));

    assert_eq!(failed(&mut wired).as_deref(), Some("fix the tests"));
    assert_eq!(wired.app.chat_input.submitted_text(), "another prompt");
}

#[tokio::test]
async fn the_replaced_sessions_events_stay_off_the_new_conversation() {
    let mut wired = Wired::ready();
    wired.submit("/clear");

    wired.notify("history/entryAdded", late_reply());

    assert_eq!(
        messages(&wired.app),
        [(
            "command_status".to_owned(),
            "New conversation started.".to_owned()
        )]
    );
}

#[tokio::test]
async fn the_sessions_page_waits_for_the_clear() {
    let mut wired = Wired::ready();
    wired.submit("/clear");

    assert!(!vibe_rs::sessions_page::left_opens_now(&wired.app));
    vibe_rs::sessions_page::open(
        &mut wired.app,
        &wired.client,
        vibe_rs::sessions_page::Trigger::Footer,
    );
    assert!(!wired.app.sessions_page.open);
}

#[tokio::test]
async fn a_handoff_of_the_replaced_session_does_not_move_the_clear() {
    let mut wired = Wired::ready();
    wired.submit("/clear");

    wired.notify(
        "session/contextCleared",
        serde_json::json!({
            "oldSessionId": "session",
            "state": {"eventId": 1, "session": {"id": "handoff"}, "history": []},
        }),
    );

    assert_eq!(wired.app.session.session_id.as_deref(), Some("session"));
    assert!(in_flight(&wired.app));
}

#[tokio::test]
async fn a_connection_resync_during_the_clear_reads_the_new_session_once_it_lands() {
    let mut wired = Wired::ready();
    wired.submit("/clear");

    vibe_rs::resync::on_resync(&mut wired.app, &wired.client);
    assert!(
        !wired
            .sent_methods()
            .await
            .contains(&"session/read".to_owned()),
        "the replaced session is not read again"
    );

    confirmed(&mut wired, None);

    let read = next_frame_for(&mut wired, "session/read").await;
    assert_eq!(read["params"]["sessionId"], "new-session");
}

#[tokio::test]
async fn a_resync_read_answering_during_the_clear_is_not_adopted() {
    let mut wired = Wired::ready();
    vibe_rs::resync::on_resync(&mut wired.app, &wired.client);
    let vibe_rs::resync::Gate::Reading { read, .. } = wired.app.session.resync else {
        panic!("the resync reads the session");
    };
    wired.submit("/clear");
    let kept: PublicSessionState = serde_json::from_value(serde_json::json!({
        "eventId": 1,
        "session": {"id": "session"},
        "history": [{
            "id": "m1",
            "type": "message",
            "role": "user",
            "content": [{"type": "text", "text": "hi"}],
        }],
    }))
    .unwrap();

    vibe_rs::resync::apply_event(
        &mut wired.app,
        &wired.client,
        vibe_rs::resync::Event::Read {
            session_id: "session".into(),
            read,
            state: Ok(Box::new(kept)),
        },
    );

    assert_eq!(
        messages(&wired.app),
        [(
            "command_status".to_owned(),
            "New conversation started.".to_owned()
        )]
    );
    wired.sent_frames().await;
    confirmed(&mut wired, None);
    let read = next_frame_for(&mut wired, "session/read").await;
    assert_eq!(read["params"]["sessionId"], "new-session");
}

#[tokio::test]
async fn a_resync_deferred_by_a_refused_clear_reads_the_kept_session_once() {
    let mut wired = Wired::ready();
    wired.submit("/clear");
    vibe_rs::resync::on_resync(&mut wired.app, &wired.client);
    wired.sent_frames().await;

    failed(&mut wired);

    let reads: Vec<_> = wired
        .sent_frames()
        .await
        .into_iter()
        .filter(|frame| frame["method"] == "session/read")
        .collect();
    assert_eq!(reads.len(), 1);
    assert_eq!(reads[0]["params"]["sessionId"], "session");
}

#[tokio::test]
async fn the_replaced_sessions_dialogs_close_quietly_when_the_clear_lands() {
    let mut wired = Wired::ready();
    let callback: vibe_rs::server::ApprovalCallback = serde_json::from_value(serde_json::json!({
        "callbackId": "cb-1",
        "sessionId": "session",
        "detail": {"kind": "approval", "effect": {"toolName": "bash"}},
    }))
    .unwrap();
    wired.app.approval.enqueue(callback).unwrap();
    vibe_rs::approval::show_pending(&mut wired.app);
    wired.submit("/clear");
    wired.notify(
        "history/entryUpdated",
        serde_json::json!({
            "sessionId": "session",
            "entryId": "cb-1",
            "patch": [
                {"op": "replace", "path": "/generationStatus", "value": "completed"},
                {"op": "replace", "path": "/state", "value": {"status": "expired", "reason": "timed out"}},
            ],
        }),
    );
    assert!(
        wired.app.approval.open,
        "it belongs to a session still alive"
    );

    confirmed(&mut wired, None);

    assert!(!wired.app.approval.open);
    assert!(wired.app.approval.active.is_none());
    assert_eq!(
        messages(&wired.app),
        [(
            "command_status".to_owned(),
            "New conversation started.".to_owned()
        )],
        "no notice about the old session's approval"
    );
}
