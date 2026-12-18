//! A thread shown inline: its row turns into a divider, its exchanges and input box follow it in the live conversation.

use serde_json::{json, Value};

use super::{Exchange, State};
use crate::app::{App, ChatInput};
use crate::transcript::{local, Transcript};
use crate::utils::scroll::ScrollAnchor;

const THINKING: &str = "Thinking…";
const DIVIDER: &str = "· answered from the conversation above, never added to it";
/// The first question's length in a thread's row in the main chat.
const ROW_QUESTION_CHARS: usize = 60;
const ROW_PREFIX: &str = "btw-side-chat-";
const QUESTION_PREFIX: &str = "btw-q-";
const ANSWER_PREFIX: &str = "btw-a-";
const INPUT_PREFIX: &str = "btw-i-";
/// Roles of their own, so the main chat's prompt and reply logic never takes them for its own.
pub const QUESTION_ROLE: &str = "side_question";
pub const ANSWER_ROLE: &str = "side_answer";
/// The thread's input box: one text block, or the text split at the caret in two while it has the keyboard.
pub const INPUT_ROLE: &str = "side_input";

/// Write thread `index` under its divider, in its row's place or at the bottom for a new thread.
pub(super) fn show(app: &mut App, index: usize) {
    let Some(thread) = app.side_question.threads.get(index) else {
        return;
    };
    app.view.transcript.aside(|transcript| {
        let mut above = row_id(index);
        local::add_message(transcript, &above, "side_chat_divider", DIVIDER);
        for (number, exchange) in thread.exchanges.iter().enumerate() {
            for id in push_exchange(transcript, index, number, exchange) {
                transcript.place_after(&id, &above);
                above = id;
            }
        }
        let input = input_id(index);
        transcript.add(&input_entry(&input, json!([{"type": "text", "text": ""}])));
        transcript.place_after(&input, &above);
    });
    sync_input(app);
}

/// Write the open thread's input box when its draft or caret changed since the last frame.
pub(super) fn sync_input(app: &mut App) {
    let state = &app.side_question;
    if !state.open {
        return;
    }
    let id = input_id(state.current);
    let draft = match (state.typing, state.threads.get(state.current)) {
        (true, _) => &app.chat_input,
        (false, Some(thread)) => &thread.draft,
        (false, None) => return,
    };
    let content = input_content(draft, state.typing);
    let typing = state.typing;
    let transcript = &mut app.view.transcript;
    let Some(shown) = transcript.entry_content(&id) else {
        return;
    };
    if shown == content {
        return;
    }
    transcript.add_aside(&input_entry(&id, content));
    // An edit in the box brings it into view; taking the keyboard leaves the view where it is.
    let edited = typing && shown.as_array().is_some_and(|blocks| blocks.len() == 2);
    if edited {
        app.view.reveal_entry = transcript.entry_by_id(&id).map(|entry| entry.index);
    }
}

fn input_content(draft: &ChatInput, typing: bool) -> Value {
    let text = draft.input.as_str();
    match typing {
        true => {
            let (before, after) = text.split_at(draft.cursor.min(text.len()));
            json!([{"type": "text", "text": before}, {"type": "text", "text": after}])
        }
        false => json!([{"type": "text", "text": text}]),
    }
}

fn input_entry(id: &str, content: Value) -> Value {
    json!({"entry": {
        "id": id,
        "type": "message",
        "role": INPUT_ROLE,
        "content": content,
        "generationStatus": "completed",
        "local": true,
    }})
}

fn input_id(thread: usize) -> String {
    format!("{INPUT_PREFIX}{thread}")
}

/// The thread whose input box entry `id` is.
pub fn input_thread(id: &str) -> Option<usize> {
    id.strip_prefix(INPUT_PREFIX)?.parse().ok()
}

/// Take thread `index`'s exchanges out of the conversation, leaving its row, or nothing for an empty thread.
pub(super) fn hide(app: &mut App, index: usize) {
    let count = app
        .side_question
        .threads
        .get(index)
        .map_or(0, |thread| thread.exchanges.len());
    remove_exchanges(&mut app.view.transcript, index, count);
    app.view.transcript.remove(&input_id(index));
    match count {
        0 => app.view.transcript.remove(&row_id(index)),
        _ => mark_in_main_chat(app, index),
    }
}

fn push_exchange(
    transcript: &mut Transcript,
    thread: usize,
    number: usize,
    exchange: &Exchange,
) -> [String; 2] {
    let question = question_id(thread, number);
    local::add_message(transcript, &question, QUESTION_ROLE, &exchange.question);
    [question, write_answer(transcript, thread, number, exchange)]
}

/// Write exchange `number`'s answer as it stands, returning its entry id.
pub(super) fn write_answer(
    transcript: &mut Transcript,
    thread: usize,
    number: usize,
    exchange: &Exchange,
) -> String {
    let answer = format!("{ANSWER_PREFIX}{thread}-{number}");
    match &exchange.answer {
        None if exchange.streamed.is_empty() => {
            local::add_progress_status(transcript, &answer, THINKING)
        }
        None => local::add_message(transcript, &answer, ANSWER_ROLE, &exchange.streamed),
        Some(Ok(text)) => local::add_message(transcript, &answer, ANSWER_ROLE, text),
        Some(Err(error)) => {
            local::add_command_error(transcript, &answer, &format!("Could not answer: {error}"))
        }
    }
    answer
}

fn remove_exchanges(transcript: &mut Transcript, thread: usize, count: usize) {
    for number in 0..count {
        transcript.remove(&question_id(thread, number));
        transcript.remove(&format!("{ANSWER_PREFIX}{thread}-{number}"));
    }
}

fn question_id(thread: usize, number: usize) -> String {
    format!("{QUESTION_PREFIX}{thread}-{number}")
}

/// Bring thread `thread`'s question `number` to the top of the view.
pub(super) fn show_question(app: &mut App, thread: usize, number: usize) {
    let entry = app
        .view
        .transcript
        .entry_by_id(&question_id(thread, number));
    app.view.scroll_to_entry = entry.map(|entry| entry.index);
}

/// Whether transcript entry `id` is a side thread's question, answer or input box.
pub fn in_thread(id: &str) -> bool {
    [QUESTION_PREFIX, ANSWER_PREFIX, INPUT_PREFIX]
        .iter()
        .any(|prefix| id.starts_with(prefix))
}

/// The row id of the thread transcript entry `id` belongs to: a click on its rail folds that thread.
pub fn rail_key(id: &str) -> Option<String> {
    let rest = [QUESTION_PREFIX, ANSWER_PREFIX, INPUT_PREFIX]
        .iter()
        .find_map(|prefix| id.strip_prefix(prefix))?;
    let thread = rest.split('-').next()?.parse().ok()?;
    Some(row_id(thread))
}

/// The side chat a main-chat row reopens, from the row's id; `None` for any other entry.
pub fn row_thread(id: &str) -> Option<usize> {
    id.strip_prefix(ROW_PREFIX)?.parse().ok()
}

pub(super) fn row_id(index: usize) -> String {
    format!("{ROW_PREFIX}{index}")
}

/// Hold thread `index`'s row where it shows while the lines below it change.
pub(super) fn row_anchor(app: &App, index: usize) -> Option<ScrollAnchor> {
    let row = app.view.transcript.entry_by_id(&row_id(index))?.index;
    let rows = &app.view.entry_rows;
    let &(index, top, height) = rows.iter().find(|(entry, _, _)| *entry == row)?;
    Some(ScrollAnchor {
        index,
        row: top,
        height,
        landing: u16::try_from(top.max(0)).unwrap_or_default(),
        inset: app.view.sticky_prompt.map_or(0, |(_, rows)| rows),
        key: None,
        reveal: false,
    })
}

/// Write side chat `index`'s row in the main chat: in place once it exists, none while it is empty.
pub(super) fn mark_in_main_chat(app: &mut App, index: usize) {
    let Some(thread) = app.side_question.threads.get(index) else {
        return;
    };
    let Some(first) = thread.exchanges.first() else {
        return;
    };
    let count = thread.exchanges.len();
    let questions = if count == 1 { "question" } else { "questions" };
    let question = crate::utils::text::multi_line(&first.question).replace('\n', " ");
    let question = crate::utils::text::ellipsize(&question, ROW_QUESTION_CHARS);
    let text = format!("· {question} · {count} {questions}");
    app.view.transcript.add_aside(&json!({"entry": {
        "id": row_id(index),
        "type": "message",
        "role": "side_chat",
        "content": [{"type": "text", "text": text}],
        "generationStatus": "completed",
        "local": true,
    }}));
}

/// Take every row and shown exchange out of the main chat, for a session that forgets its side chats.
pub(super) fn remove_rows(app: &mut App, state: &State) {
    for (index, thread) in state.threads.iter().enumerate() {
        remove_exchanges(&mut app.view.transcript, index, thread.exchanges.len());
        app.view.transcript.remove(&input_id(index));
        app.view.transcript.remove(&row_id(index));
    }
}
