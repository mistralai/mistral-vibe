//! `/btw`: threads of side questions answered from the conversation without tools, never
//! added to it, shown inline in the live conversation where they were asked, with an input box of their own.

mod chat;
mod streaming;

use std::sync::Arc;

use serde_json::json;

use crate::app::{App, ChatInput, Severity};
use crate::commands::CommandEvent;
use crate::input::deliver;
use crate::server::request_error::describe;
use crate::server::{method, Client};
use chat::{hide, mark_in_main_chat, row_anchor, show, show_question};
pub use chat::{
    in_thread, input_thread, rail_key, row_thread, ANSWER_ROLE, INPUT_ROLE, QUESTION_ROLE,
};
pub use streaming::stream;

const NOTICE_SECS: u64 = 4;
/// Threads a session keeps; a `/btw` past it asks the user to reuse one.
pub const MAX_THREADS: usize = 32;
/// Questions one thread holds; the server reads at most its last ten answers anyway.
pub const MAX_EXCHANGES: usize = 50;

/// One side question and its answer, `None` while the server is answering.
pub struct Exchange {
    pub question: String,
    pub answer: Option<Result<String, String>>,
    /// The answer as the server has written it so far, while it answers.
    pub streamed: String,
}

/// One thread: its exchanges, at most [`MAX_EXCHANGES`], and the request its pending question waits on.
#[derive(Default)]
pub struct Thread {
    pub exchanges: Vec<Exchange>,
    pub request: u64,
    /// The question typed in its box but not sent, while the box does not have the keyboard.
    pub draft: ChatInput,
}

impl Thread {
    pub fn waiting(&self) -> bool {
        let last = self.exchanges.last();
        last.is_some_and(|exchange| exchange.answer.is_none())
    }
}

/// The session's threads, at most [`MAX_THREADS`]; `current` is the one shown while `open`.
#[derive(Default)]
pub struct State {
    pub open: bool,
    pub threads: Vec<Thread>,
    pub current: usize,
    /// Numbers every question, so an answer finds its thread and a forgotten one cannot land.
    pub next_request: u64,
    /// The thread's input box has the keyboard: its draft is swapped into `app.chat_input`.
    pub typing: bool,
    /// The composer's draft, parked while the thread's box has the keyboard.
    pub draft: ChatInput,
}

impl State {
    pub fn waiting(&self) -> bool {
        self.threads.get(self.current).is_some_and(Thread::waiting)
    }

    /// The thread still waiting on `request`'s answer.
    fn waiting_on(&self, request: u64) -> Option<usize> {
        let waits = |thread: &Thread| thread.waiting() && thread.request == request;
        self.threads.iter().position(waits)
    }
}

/// `/btw [question]` starts another thread, asking `question` when given.
pub fn command(app: &mut App, client: &Arc<Client>, question: &str) {
    if start(app) && !question.is_empty() {
        ask(app, client, question);
    }
}

/// Give thread `thread`'s input box the keyboard, unfolding the thread first: a click or Enter on the box.
pub fn focus_input(app: &mut App, thread: usize) {
    if !app.side_question.open || app.side_question.current != thread {
        open(app, thread);
    }
    take_keyboard(app);
}

fn take_keyboard(app: &mut App) {
    if app.side_question.typing || !app.side_question.open {
        return;
    }
    crate::rail::leave(app);
    let state = &mut app.side_question;
    let Some(thread) = state.threads.get_mut(state.current) else {
        return;
    };
    let typed = std::mem::take(&mut thread.draft);
    state.draft = std::mem::replace(&mut app.chat_input, typed);
    state.typing = true;
}

/// Hand the keyboard back to the composer, keeping the thread's draft.
pub fn blur(app: &mut App) {
    let state = &mut app.side_question;
    if !state.typing {
        return;
    }
    state.typing = false;
    let typed = std::mem::replace(&mut app.chat_input, std::mem::take(&mut state.draft));
    if let Some(thread) = state.threads.get_mut(state.current) {
        thread.draft = typed;
    }
}

/// Exchange the composer's draft and the parked one; a frame draws with the composer's in place.
pub fn swap_drafts(app: &mut App) {
    std::mem::swap(&mut app.chat_input, &mut app.side_question.draft);
}

/// Write the open thread's input box as it stands; called once per frame.
pub fn sync_input(app: &mut App) {
    chat::sync_input(app);
}

/// Open a new, empty thread, reusing an empty one already there; false past [`MAX_THREADS`].
pub fn start(app: &mut App) -> bool {
    let state = &mut app.side_question;
    let reusable = state
        .threads
        .last()
        .is_some_and(|thread| thread.exchanges.is_empty());
    if !reusable && state.threads.len() >= MAX_THREADS {
        let text = "Too many /btw threads: click a btw row to continue one";
        crate::ui::notice::show(app, Severity::Information, text, NOTICE_SECS);
        return false;
    }
    if !reusable {
        state.threads.push(Thread::default());
    }
    let last = state.threads.len() - 1;
    open(app, last);
    true
}

/// A prompt typed in a thread: a follow-up, once the last answer is in.
pub fn follow_up(app: &mut App, client: &Arc<Client>, question: &str) -> bool {
    let refusal = match app.side_question.threads.get(app.side_question.current) {
        Some(thread) if thread.waiting() => Some("Wait for the answer before asking again"),
        Some(thread) if thread.exchanges.len() >= MAX_EXCHANGES => {
            Some("This thread is full: start another with /btw")
        }
        _ if pastes_image(app, question) => Some(IMAGE_REFUSAL),
        _ => None,
    };
    if let Some(text) = refusal {
        crate::ui::notice::show(app, Severity::Information, text, NOTICE_SECS);
        return false;
    }
    ask(app, client, question);
    true
}

pub const IMAGE_REFUSAL: &str = "A /btw question is text only: remove the image";

/// Whether `text` holds an image pasted in the composer, which a side question cannot send.
pub fn pastes_image(app: &App, text: &str) -> bool {
    let labels = crate::image_placeholders::labels_in(text);
    labels
        .iter()
        .any(|label| app.chat_input.pasted_images.knows(label))
}

/// Ask `question` in the current thread, sending its answered exchanges before it.
fn ask(app: &mut App, client: &Arc<Client>, question: &str) {
    let Some(session_id) = app.session.session_id.clone() else {
        crate::ui::notice::show(app, Severity::Warning, "No active session.", NOTICE_SECS);
        return;
    };
    let state = &mut app.side_question;
    state.next_request += 1;
    let request = state.next_request;
    let Some(thread) = state.threads.get_mut(state.current) else {
        return;
    };
    let previous: Vec<_> = thread
        .exchanges
        .iter()
        .filter_map(|exchange| match &exchange.answer {
            Some(Ok(answer)) => Some(json!({"question": exchange.question, "answer": answer})),
            _ => None,
        })
        .collect();
    thread.exchanges.push(Exchange {
        question: question.to_owned(),
        answer: None,
        streamed: String::new(),
    });
    thread.request = request;
    let asked = thread.exchanges.len() - 1;
    let current = state.current;
    show(app, current);
    show_question(app, current, asked);
    let tx = app.command_tx.clone();
    let client = client.clone();
    let request_id = streaming::request_id(request);
    let params = json!({"sessionId": session_id, "question": question, "previous": previous, "requestId": request_id});
    crate::work::spawn(async move {
        let answer = client
            .request(method::SESSION_SIDE_QUESTION, params)
            .await
            .map_err(|error| describe(&error))
            .map(|value| {
                let answer = value.get("answer").and_then(|answer| answer.as_str());
                answer.unwrap_or("No answer.").to_owned()
            });
        deliver(tx, CommandEvent::SideQuestion(request, answer)).await;
    });
}

/// Put the answer to `request` in its thread; say so when that thread is not on screen.
pub fn apply(app: &mut App, request: u64, answer: Result<String, String>) {
    let state = &mut app.side_question;
    let Some(index) = state.waiting_on(request) else {
        return;
    };
    let exchanges = &mut state.threads[index].exchanges;
    let answered = exchanges.len() - 1;
    exchanges[answered].answer = Some(answer);
    if state.open && state.current == index {
        show(app, index);
        return show_question(app, index, answered);
    }
    mark_in_main_chat(app, index);
    let text = "Your /btw question has an answer: click its row to read it";
    crate::ui::notice::show(app, Severity::Information, text, NOTICE_SECS);
}

/// Unfold thread `index` under its row, which holds its place; a new thread opens at the bottom.
pub fn open(app: &mut App, index: usize) {
    let state = &app.side_question;
    if index >= state.threads.len() || state.open && state.current == index {
        return;
    }
    // Folding another thread first moves the rows below it, so only a row seen with none open holds.
    let anchor = (!state.open).then(|| row_anchor(app, index)).flatten();
    leave(app);
    app.side_question.open = true;
    app.side_question.current = index;
    show(app, index);
    match anchor {
        Some(anchor) => app.view.scroll_anchor = Some(anchor),
        None if app.side_question.threads[index].exchanges.is_empty() => app.view.to_bottom(),
        None => show_question(app, index, 0),
    }
    take_keyboard(app);
}

/// A click on a thread's row or divider: unfold it, or fold the one showing back into the main chat.
pub fn toggle(app: &mut App, index: usize) {
    match app.side_question.open && app.side_question.current == index {
        true => close(app),
        false => open(app, index),
    }
}

/// Esc: fold the thread back into its row, which holds its place.
pub fn close(app: &mut App) {
    let anchor = row_anchor(app, app.side_question.current);
    if leave(app) {
        app.view.scroll_anchor = anchor;
    }
}

/// Fold the shown thread into its row; false when none shows.
fn leave(app: &mut App) -> bool {
    if !app.side_question.open {
        return false;
    }
    blur(app);
    app.side_question.open = false;
    hide(app, app.side_question.current);
    true
}

/// A session switch forgets every thread and drops questions still being answered.
pub fn reset(app: &mut App) {
    blur(app);
    let next_request = app.side_question.next_request;
    let state = std::mem::replace(
        &mut app.side_question,
        State {
            next_request,
            ..State::default()
        },
    );
    chat::remove_rows(app, &state);
}
