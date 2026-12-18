//! A `/btw` side chat stays usable and intact while the main agent floods the conversation.

use crossterm::event::MouseEventKind;
use serde_json::{json, Value};
use vibe_rs::app::App;
use vibe_rs::side_question::{apply, close, open, Exchange, State, Thread};

use crate::support::{click, mouse, redraw, rows, send_mouse};

fn entry(id: &str, kind: &str, status: &str, fields: Value) -> Value {
    let mut entry = json!({"id": id, "type": kind, "generationStatus": status, "turnId": "t1"});
    entry
        .as_object_mut()
        .unwrap()
        .extend(fields.as_object().unwrap().clone());
    json!({ "entry": entry })
}

fn message(id: &str, status: &str, text: &str) -> Value {
    let content = json!({"role": "assistant", "content": [{"type": "text", "text": text}]});
    entry(id, "message", status, content)
}

fn tool(id: &str) -> Value {
    let detail = json!({
        "kind": "generic", "toolName": "bash", "input": {"command": "make test"},
        "display": {"summary": "make test", "statusText": "make test"},
    });
    let state = json!({"status": "running", "outputText": ""});
    entry(
        id,
        "effect",
        "in_progress",
        json!({"title": "bash", "detail": detail, "state": state}),
    )
}

fn append(id: &str, path: &str, text: &str) -> Value {
    json!({"entryId": id, "patch": [{"op": "append", "path": path, "value": text}]})
}

/// One burst of main-agent work: a streamed reply and a tool streaming its output.
fn burst(app: &mut App, round: usize) {
    let reply = format!("reply-{round}");
    let run = format!("tool-{round}");
    let transcript = &mut app.view.transcript;
    transcript.add(&message(&reply, "in_progress", "Working"));
    transcript.add(&tool(&run));
    for line in 0..20 {
        transcript.update(&append(&reply, "/content/0/text", &format!(" step {line}")));
        transcript.update(&append(
            &run,
            "/state/outputText",
            &format!("line {line}\n"),
        ));
    }
}

fn side_chat_with_question() -> App {
    let mut app = App::default();
    app.session.session_id = Some("s1".into());
    app.view
        .transcript
        .add(&message("start", "completed", "Starting the refactor."));
    app.side_question = State {
        threads: vec![Thread {
            exchanges: vec![Exchange {
                question: "what is it doing?".into(),
                answer: None,
                streamed: String::new(),
            }],
            request: 7,
            ..Thread::default()
        }],
        ..State::default()
    };
    open(&mut app, 0);
    app
}

#[test]
fn a_flood_of_main_work_never_breaks_or_moves_the_open_side_chat() {
    let mut app = side_chat_with_question();
    for round in 0..40 {
        burst(&mut app, round);
        let screen = rows(&redraw(&mut app)).join("\n");
        assert!(screen.contains("what is it doing?"), "{screen}");
        send_mouse(&mut app, mouse(MouseEventKind::ScrollUp, 10, 5));
        click(&mut app, 4, (round % 18) as u16 + 1);
        app.toggle_tools();
        if !app.side_question.open {
            open(&mut app, 0);
        }
    }
    assert_eq!(app.side_question.threads[0].exchanges.len(), 1);
    assert!(app.view.transcript.contains("btw-q-0-0"));
    apply(&mut app, 7, Ok("Refactoring the parser.".into()));
    let answer = app.view.transcript.entry_content("btw-a-0-0");
    assert!(answer.is_some_and(|content| content.to_string().contains("Refactoring the parser.")));
    redraw(&mut app);
}

#[test]
fn the_main_chat_keeps_every_streamed_entry_and_one_row_after_the_side_chat() {
    let mut app = side_chat_with_question();
    for round in 0..40 {
        burst(&mut app, round);
        redraw(&mut app);
    }
    apply(&mut app, 7, Ok("Refactoring the parser.".into()));
    let thread = app
        .view
        .transcript
        .entry_by_id("btw-a-0-0")
        .map(|entry| entry.index);
    let first_reply = app
        .view
        .transcript
        .entry_by_id("reply-0")
        .map(|entry| entry.index);
    assert!(
        thread < first_reply,
        "the thread stays above the work streamed after it"
    );
    close(&mut app);
    let main = &app.view.transcript;
    assert!((0..40).all(|round| main.contains(&format!("reply-{round}"))));
    let rows = (0..main.entry_count())
        .filter_map(|index| main.entry(index))
        .filter(|entry| entry.id.starts_with("btw-side-chat-"))
        .count();
    assert_eq!(rows, 1);
    assert!(!main.contains("btw-a-0-0"));
    redraw(&mut app);
}

#[tokio::test]
async fn a_compaction_mid_turn_keeps_every_side_chat_and_its_answer() {
    let mut app = side_chat_with_question();
    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    vibe_rs::commands::compact::apply_compacted_notification(
        &mut app,
        &client,
        &json!({"sessionId": "s2"}),
    );
    assert_eq!(app.session.session_id.as_deref(), Some("s2"));
    assert!(app.side_question.open);
    apply(&mut app, 7, Ok("Refactoring the parser.".into()));
    assert!(app.side_question.threads[0].exchanges[0].answer.is_some());
    redraw(&mut app);
}

#[test]
fn navigation_mode_and_search_reach_the_open_thread_and_the_conversation() {
    let mut app = side_chat_with_question();
    assert!(vibe_rs::session_nav::reachable(&app));
    vibe_rs::transcript_search::command(&mut app, "step");
    redraw(&mut app);
    assert!(app.side_question.open);
    close(&mut app);
    assert!(vibe_rs::session_nav::reachable(&app));
}

#[test]
fn an_answer_keeps_streaming_across_a_compaction_handoff() {
    let mut app = side_chat_with_question();
    app.session.status = vibe_rs::app::Status::Ready;
    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    vibe_rs::commands::compact::apply_compacted_notification(
        &mut app,
        &client,
        &json!({"sessionId": "s2"}),
    );
    let delta = vibe_rs::server::Notification {
        method: "session/sideQuestion/delta".into(),
        params: json!({"sessionId": "s1", "requestId": "btw-7", "text": "Refactoring"}),
    };
    vibe_rs::event_handler::apply_notification(&mut app, &client, &delta);
    assert_eq!(
        app.side_question.threads[0].exchanges[0].streamed,
        "Refactoring"
    );
}
