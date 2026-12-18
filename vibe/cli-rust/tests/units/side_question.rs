//! `/btw` threads: each has its own row in the main chat, unfolds inline, and answers land only in the thread that asked.

use vibe_rs::app::App;
use vibe_rs::side_question::{
    apply, blur, close, focus_input, open, start, stream, toggle, Exchange, State, Thread,
};

fn pending(question: &str, request: u64) -> Thread {
    Thread {
        exchanges: vec![Exchange {
            question: question.into(),
            answer: None,
            streamed: String::new(),
        }],
        request,
        ..Thread::default()
    }
}

fn with_threads(threads: Vec<Thread>) -> App {
    let mut app = App::default();
    app.session.session_id = Some("s1".into());
    app.side_question = State {
        threads,
        ..State::default()
    };
    app
}

fn shown_answer(app: &App, thread: usize) -> Option<String> {
    let content = app
        .view
        .transcript
        .entry_content(&format!("btw-a-{thread}-0"))?;
    let text = content.pointer("/0/text")?.as_str()?;
    (text != "Thinking…").then(|| text.to_owned())
}

#[test]
fn an_open_thread_shows_its_answer_inline_under_the_conversation() {
    let mut app = with_threads(vec![pending("what now?", 3)]);
    main_message(&mut app, "main-1");
    open(&mut app, 0);
    apply(&mut app, 3, Ok("Running the tests.".into()));
    assert_eq!(shown_answer(&app, 0).as_deref(), Some("Running the tests."));
    let expected = [
        "main-1",
        "btw-side-chat-0",
        "btw-q-0-0",
        "btw-a-0-0",
        "btw-i-0",
    ];
    assert_eq!(ids(&app.view.transcript), expected);
}

#[test]
fn an_open_thread_types_in_its_own_box_and_the_composer_keeps_its_draft() {
    let mut app = with_threads(vec![pending("first?", 1)]);
    app.chat_input.input = "main draft".into();
    open(&mut app, 0);
    assert!(app.side_question.typing);
    assert_eq!(app.chat_input.input, "");
    app.chat_input.input = "and why".into();
    app.chat_input.cursor = 7;
    let screen = crate::support::rows(&crate::support::redraw(&mut app)).join("\n");
    assert!(screen.contains("> and why"), "{screen}");
    assert!(screen.contains("main draft"), "{screen}");
    blur(&mut app);
    assert_eq!(app.chat_input.input, "main draft");
    focus_input(&mut app, 0);
    assert_eq!(app.chat_input.input, "and why");
    close(&mut app);
    assert!(!app.side_question.typing);
    assert_eq!(app.chat_input.input, "main draft");
}

#[tokio::test]
async fn enter_in_the_box_asks_the_thread_and_never_the_agent() {
    let mut app = with_threads(vec![Thread {
        exchanges: vec![Exchange {
            question: "first?".into(),
            answer: Some(Ok("yes".into())),
            streamed: String::new(),
        }],
        request: 1,
        ..Thread::default()
    }]);
    app.session.status = vibe_rs::app::Status::Ready;
    open(&mut app, 0);
    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    let (tx, _rx) = tokio::sync::mpsc::channel(4);
    app.chat_input.load_full_text("/clear".into());
    vibe_rs::commands::submission::submit(&mut app, &client, &tx);
    assert_eq!(app.side_question.threads[0].exchanges.len(), 2);
    assert_eq!(app.side_question.threads[0].exchanges[1].question, "/clear");
    assert!(app.view.transcript.contains("btw-q-0-1"));
    assert_eq!(app.chat_input.input, "");
}

#[test]
fn each_side_chat_leaves_its_own_row_and_a_row_reopens_its_thread() {
    let mut app = with_threads(vec![pending("first?", 1), pending("second?", 2)]);
    open(&mut app, 0);
    close(&mut app);
    open(&mut app, 1);
    close(&mut app);
    assert!(app.view.transcript.contains("btw-side-chat-0"));
    assert!(app.view.transcript.contains("btw-side-chat-1"));
    apply(&mut app, 1, Ok("about the first".into()));
    open(&mut app, 0);
    assert_eq!(shown_answer(&app, 0).as_deref(), Some("about the first"));
    assert!(app.view.transcript.contains("btw-side-chat-1"));
}

#[test]
fn an_answer_lands_only_in_the_thread_that_asked() {
    let mut app = with_threads(vec![pending("first?", 1), pending("second?", 2)]);
    open(&mut app, 1);
    apply(&mut app, 1, Ok("about the first".into()));
    assert_eq!(shown_answer(&app, 1), None);
    assert!(!app.view.transcript.contains("btw-a-0-0"));
    assert!(app.side_question.waiting());
}

#[test]
fn a_new_btw_starts_another_thread_and_reuses_an_empty_one() {
    let mut app = with_threads(vec![pending("first?", 1)]);
    start(&mut app);
    assert_eq!(app.side_question.threads.len(), 2);
    assert_eq!(app.side_question.current, 1);
    start(&mut app);
    assert_eq!(app.side_question.threads.len(), 2);
}

fn main_message(app: &mut App, id: &str) {
    app.view.transcript.add(&serde_json::json!({"entry": {
        "id": id, "type": "message", "role": "assistant",
        "content": [{"type": "text", "text": id}], "generationStatus": "completed",
    }}));
}

fn ids(transcript: &vibe_rs::transcript::Transcript) -> Vec<String> {
    (0..transcript.entry_count())
        .filter_map(|index| transcript.entry(index).map(|entry| entry.id.to_owned()))
        .collect()
}

#[test]
fn a_reopened_side_chat_takes_its_rows_place_and_later_messages_follow() {
    let mut app = with_threads(vec![pending("first?", 1)]);
    main_message(&mut app, "main-1");
    open(&mut app, 0);
    close(&mut app);
    main_message(&mut app, "main-2");
    open(&mut app, 0);
    let expected = [
        "main-1",
        "btw-side-chat-0",
        "btw-q-0-0",
        "btw-a-0-0",
        "btw-i-0",
        "main-2",
    ];
    assert_eq!(ids(&app.view.transcript), expected);
}

#[test]
fn a_new_btw_leaves_the_old_row_where_it_was() {
    let mut app = with_threads(vec![pending("first?", 1)]);
    main_message(&mut app, "main-1");
    open(&mut app, 0);
    close(&mut app);
    main_message(&mut app, "main-2");
    start(&mut app);
    app.side_question.threads[1].exchanges.push(Exchange {
        question: "second?".into(),
        answer: None,
        streamed: String::new(),
    });
    close(&mut app);
    let expected = ["main-1", "btw-side-chat-0", "main-2", "btw-side-chat-1"];
    assert_eq!(ids(&app.view.transcript), expected);
}

#[test]
fn an_empty_side_chat_leaves_no_row() {
    let mut app = with_threads(Vec::new());
    start(&mut app);
    close(&mut app);
    assert!(!app.view.transcript.contains("btw-side-chat-0"));
}

#[test]
fn switching_sessions_forgets_every_side_chat_and_its_row() {
    let mut app = with_threads(vec![pending("what now?", 3)]);
    open(&mut app, 0);
    close(&mut app);
    app.set_session_id("s2".into());
    apply(&mut app, 3, Ok("about s1".into()));
    assert!(app.side_question.threads.is_empty());
    assert!(!app.view.transcript.contains("btw-side-chat-0"));
}

#[test]
fn main_work_while_a_thread_is_open_streams_below_it_and_stays_on_fold() {
    let mut app = with_threads(vec![pending("first?", 1)]);
    main_message(&mut app, "main-1");
    open(&mut app, 0);
    main_message(&mut app, "main-2");
    let expected = [
        "main-1",
        "btw-side-chat-0",
        "btw-q-0-0",
        "btw-a-0-0",
        "btw-i-0",
        "main-2",
    ];
    assert_eq!(ids(&app.view.transcript), expected);
    close(&mut app);
    assert_eq!(
        ids(&app.view.transcript),
        ["main-1", "btw-side-chat-0", "main-2"]
    );
}

#[test]
fn a_click_unfolds_a_folded_side_chat_and_folds_the_open_one() {
    let mut app = with_threads(vec![pending("first?", 1)]);
    toggle(&mut app, 0);
    assert!(app.side_question.open);
    toggle(&mut app, 0);
    assert!(!app.side_question.open);
    assert!(app.view.transcript.contains("btw-side-chat-0"));
}

#[test]
fn a_session_holds_at_most_max_threads() {
    let threads = (0..vibe_rs::side_question::MAX_THREADS)
        .map(|index| pending(&format!("q{index}?"), index as u64))
        .collect();
    let mut app = with_threads(threads);
    assert!(!start(&mut app));
    assert!(!app.side_question.open);
}

#[test]
fn folding_a_thread_takes_its_exchanges_out_of_the_conversation() {
    let mut app = with_threads(vec![pending("first?", 1)]);
    main_message(&mut app, "main-1");
    open(&mut app, 0);
    assert!(app.view.transcript.contains("btw-q-0-0"));
    close(&mut app);
    assert_eq!(ids(&app.view.transcript), ["main-1", "btw-side-chat-0"]);
}

#[test]
fn a_row_with_wide_characters_stays_on_one_clickable_line() {
    let question = "这个解析器为什么在处理很长的中文问题时会失败呢请解释一下原因和修复方法谢谢";
    let mut app = with_threads(vec![pending(question, 1)]);
    open(&mut app, 0);
    close(&mut app);
    let screen = crate::support::rows(&crate::support::redraw(&mut app));
    assert_eq!(screen.iter().filter(|row| row.contains("⏵ btw")).count(), 1);
    let row = screen.iter().position(|row| row.contains("⏵ btw")).unwrap();
    assert!(!screen[row + 1].contains('谢'), "{screen:?}");
}

#[test]
fn a_streamed_answer_grows_in_its_thread_until_the_answer_settles_it() {
    let delta = |id: &str, text: &str| serde_json::json!({"requestId": id, "text": text});
    let mut app = with_threads(vec![pending("what now?", 3)]);
    open(&mut app, 0);
    stream(&mut app, &delta("btw-3", "Running"));
    assert_eq!(shown_answer(&app, 0).as_deref(), Some("Running"));
    stream(&mut app, &delta("btw-2", "another question's"));
    assert_eq!(shown_answer(&app, 0).as_deref(), Some("Running"));
    close(&mut app);
    stream(&mut app, &delta("btw-3", "Running the"));
    open(&mut app, 0);
    assert_eq!(shown_answer(&app, 0).as_deref(), Some("Running the"));
    apply(&mut app, 3, Ok("Running the tests.".into()));
    stream(&mut app, &delta("btw-3", "late"));
    assert_eq!(shown_answer(&app, 0).as_deref(), Some("Running the tests."));
}

#[test]
fn a_streamed_delta_rewrites_only_the_growing_answer() {
    let answered = Exchange {
        question: "first?".into(),
        answer: Some(Ok("First answer.".into())),
        streamed: String::new(),
    };
    let mut thread = pending("second?", 3);
    thread.exchanges.insert(0, answered);
    let mut app = with_threads(vec![thread]);
    open(&mut app, 0);
    let rev = |app: &App, id: &str| app.view.transcript.entry_by_id(id).map(|entry| entry.rev);
    let before = [
        "btw-side-chat-0",
        "btw-q-0-0",
        "btw-a-0-0",
        "btw-q-0-1",
        "btw-i-0",
    ]
    .map(|id| rev(&app, id));
    stream(
        &mut app,
        &serde_json::json!({"requestId": "btw-3", "text": "Growing"}),
    );
    let after = [
        "btw-side-chat-0",
        "btw-q-0-0",
        "btw-a-0-0",
        "btw-q-0-1",
        "btw-i-0",
    ]
    .map(|id| rev(&app, id));
    assert_eq!(before, after);
    let content = app.view.transcript.entry_content("btw-a-0-1").unwrap();
    assert_eq!(
        content.pointer("/0/text").and_then(|t| t.as_str()),
        Some("Growing")
    );
}

#[tokio::test]
async fn an_in_place_rewind_forgets_every_side_chat_and_drops_late_answers() {
    let mut app = with_threads(vec![pending("what now?", 3)]);
    main_message(&mut app, "main-1");
    open(&mut app, 0);
    close(&mut app);
    let state = serde_json::from_value(serde_json::json!({
        "eventId": 9, "session": {"id": "s1"}, "history": [],
    }))
    .unwrap();
    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    vibe_rs::rewind::apply_event(
        &mut app,
        &client,
        vibe_rs::rewind::Event::Done {
            entry_id: "main-1".into(),
            message: "again".into(),
            restore_errors: Vec::new(),
            old_session_id: "s1".into(),
            inplace: true,
            state: Box::new(state),
        },
    );
    assert!(app.side_question.threads.is_empty());
    apply(&mut app, 3, Ok("late".into()));
    assert!(!app.view.transcript.contains("btw-side-chat-0"));
}

#[test]
fn each_thread_keeps_its_own_unsent_draft() {
    let mut app = with_threads(vec![pending("a?", 1), pending("b?", 2)]);
    app.chat_input.input = "main draft".into();
    open(&mut app, 0);
    app.chat_input.input = "for a".into();
    blur(&mut app);
    open(&mut app, 1);
    assert_eq!(app.chat_input.input, "");
    app.chat_input.input = "for b".into();
    focus_input(&mut app, 0);
    assert_eq!(app.chat_input.input, "for a");
    close(&mut app);
    assert_eq!(app.chat_input.input, "main draft");
    focus_input(&mut app, 1);
    assert_eq!(app.chat_input.input, "for b");
}

#[tokio::test]
async fn a_pasted_image_in_the_box_is_refused_and_kept() {
    let mut app = with_threads(vec![pending("a?", 1)]);
    app.side_question.threads[0].exchanges[0].answer = Some(Ok("yes".into()));
    app.session.status = vibe_rs::app::Status::Ready;
    open(&mut app, 0);
    let label = app.chat_input.pasted_images.register("/tmp/shot.png", 0);
    app.chat_input.load_full_text(format!("what is {label}?"));
    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    let (tx, _rx) = tokio::sync::mpsc::channel(4);
    vibe_rs::commands::submission::submit(&mut app, &client, &tx);
    assert_eq!(app.side_question.threads[0].exchanges.len(), 1);
    assert_eq!(app.chat_input.input, format!("what is {label}?"));
}

#[tokio::test]
async fn btw_with_a_pasted_image_keeps_the_draft_and_starts_no_thread() {
    for status in [vibe_rs::app::Status::Ready, vibe_rs::app::Status::Starting] {
        refuses_a_pasted_image(status);
    }
}

fn refuses_a_pasted_image(status: vibe_rs::app::Status) {
    let mut app = with_threads(Vec::new());
    app.session.status = status;
    let label = app.chat_input.pasted_images.register("/tmp/shot.png", 0);
    let draft = format!("/btw what is {label}?");
    app.chat_input.load_full_text(draft.clone());
    let client = std::sync::Arc::new(vibe_rs::server::Client::stub());
    let (tx, _rx) = tokio::sync::mpsc::channel(4);
    vibe_rs::commands::submission::submit(&mut app, &client, &tx);
    assert!(app.side_question.threads.is_empty());
    assert!(app.waiting.is_empty());
    assert_eq!(app.chat_input.submitted_text(), draft);
}

#[test]
fn a_typed_image_label_is_no_pasted_image() {
    let app = with_threads(Vec::new());
    assert!(!vibe_rs::side_question::pastes_image(
        &app,
        "what is [Image #2]?"
    ));
}
