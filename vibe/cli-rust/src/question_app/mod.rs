//! `ask_user_question` bottom-app state.

mod answers;
mod ended;
mod other;

pub use answers::{apply_event, cancel, dismiss, select, submit_other, toggle_focused, Event};
pub use ended::{
    dismiss_sessions, note_event, on_child_session_updated, on_child_updated,
    on_history_entry_updated, reconcile_children, reconcile_snapshot,
};
pub use other::{
    discard_other_edit, edit_other, handle_other_key, holds_answer, on_other_row, other_caret_at,
    other_editing, other_locked, other_typing, paste_other, OtherField,
};

use std::sync::OnceLock;
use std::time::Duration;

use crate::clock::UiInstant;

use crate::server::{CallbackAddress, UserQuestion, UserQuestionRequest};
use serde_json::Value;

use crate::app::App;

/// Keys buffered before the app appeared must not answer it.
pub const INPUT_GRACE_PERIOD: Duration = Duration::from_millis(500);
const INPUT_GRACE_PERIOD_ENV_VAR: &str = "VIBE_INPUT_GRACE_PERIOD_MS";

/// Questions queued behind the open one; past it the event loop holds further callbacks.
pub const MAX_PENDING_QUESTIONS: usize = 64;

const DEFAULT_TYPING_DEBOUNCE_MS: u64 = 1000;
const TYPING_DEBOUNCE_ENV_VAR: &str = "VIBE_TYPING_GRACE_PERIOD_MS";

/// Who answers the open question: a server callback.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum QuestionSource {
    Callback(CallbackAddress),
}

/// Whether a `user_input` callback question is open or waiting to open.
pub(crate) fn question_callback_active(app: &App) -> bool {
    let state = &app.question_app;
    state
        .pending
        .iter()
        .any(|(source, _)| matches!(source, QuestionSource::Callback(_)))
        || (state.open && matches!(state.source, Some(QuestionSource::Callback(_))))
}

/// Whether another question fits in the queue.
pub fn has_capacity(app: &App) -> bool {
    app.question_app.pending.len() < MAX_PENDING_QUESTIONS
}

/// Whether `source` is already open or queued, e.g. after the server redelivered it.
fn delivered(app: &App, source: &QuestionSource) -> bool {
    let state = &app.question_app;
    (state.open && state.source.as_ref() == Some(source))
        || state.pending.iter().any(|(queued, _)| queued == source)
}

/// Whether a delivered question waits to open while no question is shown.
pub fn waiting(app: &App) -> bool {
    app.session.status.is_started()
        && !app.question_app.open
        && !app.question_app.pending.is_empty()
}

/// How long the user must stop typing before a callback may take the input box
/// (Python `_resolve_typing_debounce_s`).
fn typing_debounce() -> Duration {
    static DEBOUNCE: OnceLock<Duration> = OnceLock::new();
    *DEBOUNCE.get_or_init(|| {
        let ms = std::env::var(TYPING_DEBOUNCE_ENV_VAR)
            .ok()
            .and_then(|value| value.parse().ok())
            .unwrap_or(DEFAULT_TYPING_DEBOUNCE_MS);
        Duration::from_millis(ms)
    })
}

/// When the next question may open, or `None` when none is waiting.
pub fn typing_pause_deadline(app: &App) -> Option<UiInstant> {
    let last = app.chat_input.last_keystroke?;
    waiting(app).then(|| last + typing_debounce())
}

/// Take the input box with the oldest delivered question once the user has paused.
pub fn show_pending(app: &mut App) {
    if !app.session.status.is_started()
        || app.question_app.open
        || typing_pause_deadline(app).is_some_and(|deadline| crate::clock::now() < deadline)
    {
        return;
    }
    let Some((source, request)) = app.question_app.pending.pop_front() else {
        return;
    };
    app.rail.above_answer = false;
    let state = &mut app.question_app;
    state.open = true;
    state.source = Some(source);
    state.questions = request.questions;
    state.footer_note = request.footer_note;
    state.current_question_idx = 0;
    state.list = Default::default();
    state.answers.clear();
    state.multi_selections.clear();
    state.other_texts.clear();
    state.other_cursor = 0;
    state.other_scroll = 0;
    state.other_unlocked = false;
    state.other_field = None;
    state.tab_areas.clear();
    state.mount_time = Some(crate::clock::now());
    crate::terminal_notifier::action_required(app);
}

/// Accept a `callback/call` of kind `user_input`, or return `false` so the event loop
/// retains it while the queue is full. The app opens straight away unless the user is
/// mid-keystroke or another question is open.
pub fn on_callback_call(app: &mut App, params: &Value) -> bool {
    let Some(callback) = params.get("callback") else {
        return true;
    };
    if callback.pointer("/detail/kind").and_then(Value::as_str) != Some("user_input") {
        return true;
    }
    let (Some(address), Some(request)) = (
        CallbackAddress::parse(callback),
        callback
            .pointer("/detail/request")
            .cloned()
            .and_then(|request| serde_json::from_value::<UserQuestionRequest>(request).ok()),
    ) else {
        tracing::warn!(?params, "user_input callback missing callbackId or request");
        return true;
    };
    let source = QuestionSource::Callback(address);
    if request.questions.is_empty() || delivered(app, &source) {
        return true;
    }
    if !has_capacity(app) {
        tracing::debug!("question backlog full; deferring callback delivery");
        return false;
    }
    if let Some(title) = callback.get("title").and_then(Value::as_str) {
        app.view.loading.begin_action_required(title);
        app.question_app.title = Some(title.to_owned());
    }
    ended::note_asked(app, &source, None);
    app.question_app.pending.push_back((source, request));
    show_pending(app);
    true
}

pub fn current_question(app: &App) -> &UserQuestion {
    &app.question_app.questions[app.question_app.current_question_idx]
}

/// Whether the open questions show tabs, which Tab, Shift+Tab, ←→ and clicks switch.
pub fn has_tabs(app: &App) -> bool {
    app.question_app.questions.len() > 1
}

pub fn has_other(app: &App) -> bool {
    !current_question(app).hide_other
}

pub fn total_options(app: &App) -> usize {
    let question = current_question(app);
    question.options.len() + usize::from(has_other(app)) + usize::from(question.multi_select)
}

/// Index of the free-text row, or `None` when the question hides it.
pub fn other_option_idx(app: &App) -> Option<usize> {
    has_other(app).then(|| current_question(app).options.len())
}

/// Index of the submit row, or `None` outside multi-select.
pub fn submit_option_idx(app: &App) -> Option<usize> {
    let question = current_question(app);
    question
        .multi_select
        .then(|| question.options.len() + usize::from(has_other(app)))
}

pub fn is_other_selected(app: &App) -> bool {
    other_option_idx(app) == Some(app.question_app.list.selected())
}

pub fn is_submit_selected(app: &App) -> bool {
    submit_option_idx(app) == Some(app.question_app.list.selected())
}

pub fn is_within_grace_period(app: &App) -> bool {
    app.question_app
        .mount_time
        .is_some_and(|at| crate::clock::since(at) < input_grace_period())
}

/// `INPUT_GRACE_PERIOD`, overridable so replayed keys can answer at once.
pub fn input_grace_period() -> Duration {
    let ms = std::env::var(INPUT_GRACE_PERIOD_ENV_VAR)
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(INPUT_GRACE_PERIOD.as_millis() as u64);
    Duration::from_millis(ms)
}

/// The free-text answer typed for `question_idx`.
pub fn other_text(app: &App, question_idx: usize) -> &str {
    app.question_app
        .other_texts
        .get(&question_idx)
        .map_or("", String::as_str)
}

/// Move the cursor, parking the free-text caret at the end of its stored value.
pub fn set_selected_option(app: &mut App, option_idx: usize) {
    app.question_app.list.highlight(option_idx);
    app.question_app.other_cursor = other_text(app, app.question_app.current_question_idx).len();
    app.question_app.other_unlocked = false;
}

/// Move by keyboard and reattach the viewport to the selected option.
pub fn navigate_to_option(app: &mut App, option_idx: usize) {
    set_selected_option(app, option_idx);
    app.question_app.list.follow();
}

pub fn move_up(app: &mut App) {
    step(app, false);
}

pub fn move_down(app: &mut App) {
    step(app, true);
}

fn step(app: &mut App, down: bool) {
    let total = total_options(app);
    app.question_app.list.step(down, total, true, |_| true);
    app.question_app.other_cursor = other_text(app, app.question_app.current_question_idx).len();
    app.question_app.other_unlocked = false;
}

pub fn next_question(app: &mut App) {
    let new_idx = (app.question_app.current_question_idx + 1) % app.question_app.questions.len();
    switch_question(app, new_idx);
}

pub fn prev_question(app: &mut App) {
    let len = app.question_app.questions.len();
    let new_idx = (app.question_app.current_question_idx + len - 1) % len;
    switch_question(app, new_idx);
}

pub fn switch_question(app: &mut App, new_idx: usize) {
    app.question_app.current_question_idx = new_idx;
    app.question_app.other_scroll = 0;
    navigate_to_option(app, restore_cursor(app, new_idx));
}

/// The option index to restore the cursor to for a previously answered question.
fn restore_cursor(app: &App, question_idx: usize) -> usize {
    let question = &app.question_app.questions[question_idx];
    if question.multi_select {
        return app
            .question_app
            .multi_selections
            .get(&question_idx)
            .and_then(|selections| selections.iter().min().copied())
            .unwrap_or(0);
    }
    answered_option(app, question_idx).unwrap_or(0)
}

/// The option a single-select question was last answered with, the free-text row for a typed answer.
pub fn answered_option(app: &App, question_idx: usize) -> Option<usize> {
    let question = &app.question_app.questions[question_idx];
    if question.multi_select {
        return None;
    }
    let (answer_text, is_other) = app.question_app.answers.get(&question_idx)?;
    if *is_other {
        return Some(question.options.len());
    }
    question
        .options
        .iter()
        .position(|option| &option.label == answer_text)
}
