//! Slash-command dispatch and queued prompt submission.

use std::sync::Arc;

use crate::server::Client;
use crate::server::{
    method, ContentBlock, PreparedPrompt, TurnEnqueueParams, TurnInputEntry, TurnInterruptParams,
    TurnStartParams,
};
use serde_json::json;
use tokio::sync::mpsc;

use super::gate::{self, Blocker};
use super::waiting::Waiting;
use super::{dispatch, is_side_channel, parse, runs};
use crate::app::{App, QueuedPrompt, Severity, Status};
use crate::input_modes::{classify_submitted, submitted_value, ClassifiedInput};
use crate::message_queue::Prompt;
use crate::startup::banners;
use crate::telemetry::TelemetrySender;
use crate::transcript::local;
use crate::{completion_manager, config, message_queue};

pub(super) const NOTICE_TIMEOUT_SECS: u64 = 4;

/// Run a waiting command without touching the draft typed since: no clear, no history entry.
pub(super) fn replay(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
    command: &str,
    value: &str,
) {
    // history.add skips the empty string that run_command's clear_and_remember sees.
    let saved_draft = crate::edit_history::Snapshot::capture(&app.chat_input);
    let saved_history = std::mem::take(&mut app.chat_input.edit_history);
    dispatch::run_command(app, client, config_tx, command, value);
    saved_draft.restore(&mut app.chat_input);
    app.chat_input.edit_history = saved_history;
    completion_manager::input_changed(app);
}

/// Submit the chat input contents; true means the application should exit.
pub fn submit(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
) -> bool {
    let mode = app.chat_input.mode;
    let value = submitted_value(mode, &app.chat_input.submitted_text());
    let chips = app.chat_input.plugin_chips();
    // The session being opened is not the one shown yet: the draft waits for it.
    if matches!(app.session.status, Status::Failed) || crate::sessions_page::switching(app) {
        return false;
    }
    // An interrupt taking its prompt back is still rewinding: the input waits for it.
    if app.session.take_back_sent {
        let text = "Restoring the interrupted prompt…";
        crate::ui::notice::show(app, Severity::Information, text, NOTICE_TIMEOUT_SECS);
        return false;
    }
    // The /btw box asks its thread, whatever it holds: no command, no steer, no queue, and a running shell does not hold it.
    if app.side_question.typing {
        if !value.is_empty() && crate::side_question::follow_up(app, client, &value) {
            clear_and_remember(app, &value);
        }
        return false;
    }
    // A held queue takes a bare Enter as "send it now"; an active turn takes it
    // as "steer the accepted queue into this turn", or "interrupt it" for a
    // `/compact` heading the queue. None applies while editing.
    if value.is_empty() {
        if app.queue.paused && app.queue.selected.is_none() {
            // Releasing a held queue with Enter dismisses the what's-new body,
            // as any non-empty submission does.
            banners::dismiss_whats_new(app);
            message_queue::resume(app, client);
        } else if !message_queue::steer_pending(app, client) {
            super::compact_queue::run_now(app, client);
        }
        return false;
    }
    banners::dismiss_whats_new(app);
    // Editing a queued prompt: Enter saves it in place instead of queuing a new one.
    if app.queue.editing {
        if message_queue::confirm_consumed_edit(app) {
            return false;
        }
        clear_and_remember(app, &value);
        if message_queue::finish_consumed_edit(app) {
            message_queue::enqueue_prompt(app, client, Prompt::marked(value, chips));
        } else {
            message_queue::save_edit(app, client, Prompt::marked(value, chips));
        }
        return false;
    }
    let classified = match classify_submitted(mode, &value, &app.completion.skills) {
        ClassifiedInput::SlashCommand { command } if !runs(command, |f| f.is_on(app)) => {
            ClassifiedInput::Prompt {
                text: value.clone(),
            }
        }
        classified => classified,
    };
    // A waiting `!` runs after the prompts sent before it starts, which would miss its output.
    let prompt = matches!(
        &classified,
        ClassifiedInput::Prompt { .. } | ClassifiedInput::Skill { .. }
    );
    if prompt && super::waiting::has_shell(app) {
        reject_input(app, &value, SHELL_PENDING.to_owned());
        return false;
    }
    match classified {
        ClassifiedInput::SlashCommand { command } => {
            // Quitting needs no session: `/exit` takes over at once, as Ctrl+C does.
            if command == "/exit" {
                return dispatch::run_command(app, client, config_tx, command, &value);
            }
            // A busy `/compact` waits as a queued row, a barrier for the prompts typed after it.
            let starting = matches!(app.session.status, Status::Starting);
            if let Some(blocker) =
                gate::job(app, command).filter(|_| command == "/compact" && !starting)
            {
                if super::compact_queue::queue(app, &value) {
                    clear_and_remember(app, &value);
                    crate::telemetry::slash_command_used(app, command, "builtin");
                } else {
                    let message = format!("Slash commands cannot be queued — {}", blocker.hint());
                    reject_input(app, &value, message);
                }
                return false;
            }
            if command == "/btw" && crate::side_question::pastes_image(app, &value) {
                reject_input(app, &value, crate::side_question::IMAGE_REFUSAL.to_owned());
                return false;
            }
            // A command that cannot run yet waits behind the actions typed before it.
            let behind = !is_side_channel(command) && !app.waiting.is_empty();
            if gate::command(app, command).is_some() || behind {
                wait(app, &value, Waiting::Command(value.clone()));
                return false;
            }
            return dispatch::run_command(app, client, config_tx, command, &value);
        }
        ClassifiedInput::Skill { command, name } => {
            if defers_prompts(app) {
                if defer_prompt(app, Prompt::marked(command, chips)) {
                    clear_and_remember(app, &value);
                    crate::telemetry::slash_command_used(app, &name, "skill");
                }
            } else {
                clear_and_remember(app, &value);
                crate::telemetry::slash_command_used(app, &name, "skill");
                message_queue::enqueue_prompt(app, client, Prompt::marked(command, chips));
                message_queue::resume(app, client);
            }
        }
        ClassifiedInput::RemovedCommand { command, version } => {
            let notice = format!("{command} was removed in Vibe {version}.");
            crate::ui::notice::show_sticky(app, Severity::Warning, &notice);
            remember(app, &value);
            crate::telemetry::slash_command_used(app, command, "removed");
        }
        ClassifiedInput::Bash { command } => match shell_blocker(app) {
            Some(Blocker::Starting) => wait(app, &value, Waiting::Shell(command)),
            Some(blocker) => {
                let message = format!("Shell commands cannot be queued — {}", blocker.hint());
                reject_input(app, &value, message);
            }
            None => super::shell::run(app, client, command, &value),
        },
        ClassifiedInput::EmptyBash => {
            if gate::busy(app, true, false).is_some() {
                remember(app, &value);
            } else {
                clear_and_remember(app, &value);
            }
            local::add_command_error(
                &mut app.view.transcript,
                &new_message_id(),
                "No command provided after '!'",
            );
        }
        ClassifiedInput::Prompt { text } => {
            if defers_prompts(app) {
                if defer_prompt(app, Prompt::marked(text, chips)) {
                    clear_and_remember(app, &value);
                    record_loop_usage(app, &value);
                }
            } else {
                clear_and_remember(app, &value);
                record_loop_usage(app, &value);
                message_queue::enqueue_prompt(app, client, Prompt::marked(text, chips));
                message_queue::resume(app, client);
            }
        }
    }
    false
}

/// A queue mutation or a `/clear` is in flight: a prompt waits in the deferred slot.
fn defers_prompts(app: &App) -> bool {
    message_queue::mutation_in_flight(app) || super::clear::in_flight(app)
}

/// Hold one prompt until the in-flight mutation or `/clear` lands; a refused one stays in the composer.
fn defer_prompt(app: &mut App, prompt: Prompt) -> bool {
    if !super::clear::refuses_prompts(app) && message_queue::defer_prompt(app, prompt) {
        return true;
    }
    if super::clear::in_flight(app) {
        let text = "Wait for the new conversation to start before sending another prompt.";
        crate::ui::notice::show(app, Severity::Information, text, NOTICE_TIMEOUT_SECS);
    }
    false
}

/// What holds a typed `!` command back: one at a time, including one waiting for the session.
fn shell_blocker(app: &App) -> Option<Blocker> {
    if super::waiting::has_shell(app) {
        return Some(Blocker::Shell);
    }
    gate::shell(app)
}

const SHELL_PENDING: &str =
    "Prompts cannot be queued behind a `!` command that has not run yet — wait for it to start.";

/// Queue `action` behind the waiting ones, or keep the input when the list is full.
fn wait(app: &mut App, value: &str, action: Waiting) {
    if super::waiting::push(app, action) {
        clear_and_remember(app, value);
    } else {
        reject_input(app, value, super::waiting::FULL.to_owned());
    }
}

/// `/loop <schedule> <prompt>` reaches the model as a prompt; `has_args` tells it from the bare `/loop` that opens the manager.
fn record_loop_usage(app: &App, value: &str) {
    if parse(value) == Some("/loop") {
        crate::telemetry::slash_command_with_args(app, "/loop");
    }
}

fn reject_input(app: &mut App, value: &str, message: String) {
    crate::ui::notice::show_sticky(app, Severity::Warning, &message);
    remember(app, value);
}

/// Why a click or navigation-mode Enter cannot open `/model` or `/thinking` now.
/// A failed session keeps every typed draft without a word; a click and navigation mode say why.
pub(crate) fn model_command_refusal(app: &App) -> Option<String> {
    if matches!(app.session.status, Status::Starting | Status::Failed) {
        return Some("The session is not ready yet; try again in a moment.".to_owned());
    }
    let blocker = gate::job(app, "/model")?;
    Some(format!(
        "Slash commands cannot be queued — {}",
        blocker.hint()
    ))
}

/// Why rewind mode, which drops the queue, cannot open now: double-Esc follows typed `/rewind`'s gate.
pub(crate) fn rewind_hint(app: &App) -> Option<&'static str> {
    gate::busy(app, true, false).map(Blocker::hint)
}

pub(super) fn clear_and_remember(app: &mut App, value: &str) {
    // Any text change drops the loaded-entry state: a submitted recall must not
    // leave the composer pretending it still shows a history entry, or every
    // later Down feeds the recall.
    crate::input::reset_history_state(app);
    app.chat_input.clear();
    completion_manager::input_changed(app);
    remember(app, value);
}

fn remember(app: &mut App, value: &str) {
    // History outlives this process, and with it the placeholders' images.
    let value = app.chat_input.pasted_images.with_paths(value);
    app.chat_input.history.add(&value);
    app.chat_input.history.reset_navigation();
    app.chat_input.history.persist();
}

/// Escape while a turn runs: cancel the active turn, with the queued `/compact`,
/// drop the loading spinner, and mount the local interrupt marker. Work the
/// server has not started yet is interrupted when exactly its turn starts.
pub fn interrupt_turn(app: &mut App, client: &Arc<Client>) {
    interrupt(app, client, "interrupt_agent");
}

/// Interrupt the active turn to run the queued `/compact` or the waiting command now: a queued `/compact` stays.
pub fn interrupt_to_run_now(app: &mut App, client: &Arc<Client>, action: &str) {
    super::compact_queue::keep_through_interrupt(app);
    interrupt(app, client, action);
}

fn interrupt(app: &mut App, client: &Arc<Client>, action: &str) {
    super::compact_queue::drop_queued(app, client, None);
    let unstarted = app.session.active_turn_id.is_none();
    app.set_status(Status::Ready);
    if unstarted && app.queue.cancelled.is_some() {
        return;
    }
    crate::telemetry::user_cancelled_action(app, action);
    // Before any answer, the prompt comes back to the input instead of leaving a marker.
    if !crate::rewind::take_back_on_interrupt(app, unstarted) {
        let marker = new_message_id();
        local::add_interrupt(&mut app.view.transcript, &marker);
        // A `/retry` of the interrupted turn replaces the marker with its reply.
        super::retry::track_interrupt(app, marker);
    }
    if unstarted {
        crate::message_queue::cancel_unstarted(app);
        return;
    }
    send_interrupt(app, client);
}

/// Ask the server to interrupt the active turn, which the client stops tracking.
pub fn send_interrupt(app: &mut App, client: &Arc<Client>) {
    let (Some(session_id), Some(turn_id)) = (
        app.session.session_id.clone(),
        app.session.active_turn_id.clone(),
    ) else {
        return;
    };
    app.set_active_turn(None);
    app.session.interrupted_turn = Some(turn_id.clone());
    let client = client.clone();
    crate::work::spawn(async move {
        let params = TurnInterruptParams {
            session_id,
            expected_turn_id: turn_id,
        };
        if let Ok(value) = serde_json::to_value(params) {
            let _ = client.request(method::TURN_INTERRUPT, value).await;
        }
    });
}

/// Start an injected turn (`/retry`), hidden from the history, returning the id of the turn it started.
pub(super) async fn start_injected_turn(
    client: Arc<Client>,
    session_id: String,
    prompt: QueuedPrompt,
) -> anyhow::Result<Option<String>> {
    let params = TurnStartParams {
        idempotency_key: Some(prompt.message_id.clone()),
        session_id,
        message: vec![ContentBlock::Text { text: prompt.text }],
        injected: true,
        client_user_message_id: Some(prompt.message_id),
        auto_title: None,
        user_display_content: None,
        mention_stats: None,
    };
    let answer = client
        .request(method::TURN_START, serde_json::to_value(params)?)
        .await?;
    Ok(answer["turn"]["id"].as_str().map(str::to_owned))
}

/// Prepare the prompt (mentions, auto-title) then enqueue it as a turn.
pub(super) async fn start_turn(
    client: Arc<Client>,
    session_id: String,
    prompt: QueuedPrompt,
    telemetry: Option<TelemetrySender>,
) {
    let Ok(prepared) = client
        .request(
            method::WORKSPACE_PROMPT_PREPARE,
            json!({
                "sessionId": session_id,
                "message": &prompt.text,
                "titleContent": null,
            }),
        )
        .await
    else {
        return;
    };
    let prepared = PreparedPrompt::from_response(&prepared, &prompt.text);
    crate::telemetry::record_mentions(
        telemetry.as_ref(),
        prepared.mentions.as_ref(),
        &prompt.message_id,
    );
    let params = TurnEnqueueParams {
        idempotency_key: prompt.message_id.clone(),
        session_id,
        entries: vec![TurnInputEntry {
            annotations: Default::default(),
            content: prepared.content_blocks(&prompt.text),
            entry_id: prompt.message_id,
            role: "user",
        }],
    };
    let Ok(value) = serde_json::to_value(params) else {
        return;
    };
    let _ = client.request(method::TURN_ENQUEUE, value).await;
}

pub fn new_message_id() -> String {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    format!("rs-{nanos:x}")
}
