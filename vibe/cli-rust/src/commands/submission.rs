//! Slash-command dispatch and queued prompt submission.

use std::sync::Arc;

use crate::server::Client;
use crate::server::{
    method, ContentBlock, PreparedPrompt, TurnEnqueueParams, TurnInputEntry, TurnInterruptParams,
    TurnStartParams,
};
use serde_json::json;
use tokio::sync::mpsc;

use super::{dispatch, drops_queue, is_side_channel, parse, runs, waits_for_jobs};
use crate::app::{App, QueuedPrompt, Severity, Status};
use crate::input_modes::{classify_submitted, submitted_value, ClassifiedInput};
use crate::message_queue::Prompt;
use crate::startup::banners;
use crate::telemetry::TelemetrySender;
use crate::transcript::local;
use crate::{completion_manager, config, message_queue};

pub(super) const NOTICE_TIMEOUT_SECS: u64 = 4;

/// Replay slash commands deferred while the session was starting.
/// Returns true if a deferred `/exit` was replayed, so the caller can quit.
pub fn flush_pending(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
) -> bool {
    // Nothing was deferred: leave input and completions untouched so a bare
    // Ready does not reopen a dismissed popup.
    if app.pending_commands.is_empty() {
        return false;
    }
    let pending = std::mem::take(&mut app.pending_commands);
    // Preserve text typed after the commands were deferred; replay must not
    // clear it or record it in history (history.add skips the empty string
    // that run_command's clear_and_remember sees).
    let saved_draft = crate::edit_history::Snapshot::capture(&app.chat_input);
    let saved_history = std::mem::take(&mut app.chat_input.edit_history);
    let mut saved_input = app.chat_input.full_text();
    let mut restore_rejected = false;
    // The first rejected input refills an empty composer.
    let mut reject = |app: &mut App, value: String, message: String| {
        if saved_input.is_empty() {
            saved_input = value;
            restore_rejected = true;
        }
        crate::ui::notice::show_sticky(app, Severity::Warning, &message);
    };
    for value in pending {
        let Some(command) = parse(&value) else {
            continue;
        };
        // A queued prompt may have started a turn before deferred commands replay.
        if let Some(hint) = command_hint(app, command) {
            reject(
                app,
                value,
                format!("Slash commands cannot be queued — {hint}"),
            );
            continue;
        }
        if dispatch::run_command(app, client, config_tx, command, &value) {
            return true;
        }
    }
    if restore_rejected {
        app.chat_input.load_full_text(saved_input);
    } else {
        saved_draft.restore(&mut app.chat_input);
        app.chat_input.edit_history = saved_history;
    }
    completion_manager::input_changed(app);
    false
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
    // A held queue takes a bare Enter as "send it now"; an active turn takes it
    // as "steer the accepted queue into this turn". Neither applies while editing.
    if value.is_empty() {
        if app.queue.paused && app.queue.selected.is_none() {
            // Releasing a held queue with Enter dismisses the what's-new body,
            // as any non-empty submission does.
            banners::dismiss_whats_new(app);
            message_queue::resume(app, client);
        } else {
            message_queue::steer_pending(app, client);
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
    if !matches!(
        &classified,
        ClassifiedInput::SlashCommand { .. } | ClassifiedInput::RemovedCommand { .. }
    ) {
        if reject_while_shell_runs(app, &value) {
            return false;
        }
        if app.agents.installing {
            reject_input(app, &value, "Wait for the agent install to finish.".into());
            return false;
        }
    }
    match classified {
        ClassifiedInput::SlashCommand { command } => {
            // Defer every slash command until the session is ready: nothing
            // dispatches before it.
            if matches!(app.session.status, Status::Starting) {
                clear_and_remember(app, &value);
                app.pending_commands.push(value);
                return false;
            }
            if !is_side_channel(command) && reject_while_shell_runs(app, &value) {
                return false;
            }
            if let Some(hint) = command_hint(app, command) {
                reject_input(
                    app,
                    &value,
                    format!("Slash commands cannot be queued — {hint}"),
                );
                return false;
            }
            return dispatch::run_command(app, client, config_tx, command, &value);
        }
        ClassifiedInput::Skill { command, name } => {
            if message_queue::mutation_in_flight(app) {
                if message_queue::defer_prompt(app, Prompt::marked(command, chips)) {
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
        ClassifiedInput::Bash { command } => {
            if let Some(hint) = reject_hint(app) {
                reject_input(
                    app,
                    &value,
                    format!("Shell commands cannot be queued — {hint}"),
                );
            } else {
                super::shell::run(app, client, command, &value);
            }
        }
        ClassifiedInput::EmptyBash => {
            if reject_hint(app).is_some() {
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
            if message_queue::mutation_in_flight(app) {
                if message_queue::defer_prompt(app, Prompt::marked(text, chips)) {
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

/// A `!` shell command is waiting for the session or still running.
fn shell_in_flight(app: &App) -> bool {
    app.session.shell_operation_id.is_some() || app.session.pending_shell.is_some()
}

fn reject_while_shell_runs(app: &mut App, value: &str) -> bool {
    if !shell_in_flight(app) {
        return false;
    }
    reject_input(app, value, SHELL_REFUSAL.to_owned());
    true
}

const SHELL_REFUSAL: &str =
    "Input cannot be queued while a shell command is pending or running — wait for it to finish.";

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

/// Why this slash command cannot run now.
fn command_hint(app: &App, command: &str) -> Option<&'static str> {
    if !is_side_channel(command) {
        return idle_hint(app, drops_queue(command));
    }
    let job_running = app.compacting || app.agents.installing;
    (job_running && waits_for_jobs(command)).then_some("wait for the current job to finish.")
}

/// What a typed `/model` or `/thinking` would say now, `None` when it would run at once.
pub(crate) fn idle_command_refusal(app: &App) -> Option<String> {
    if accepts_idle_command(app) {
        return None;
    }
    if matches!(app.session.status, Status::Starting | Status::Failed) {
        return Some("The session is not ready yet; try again in a moment.".to_owned());
    }
    if shell_in_flight(app) {
        return Some(SHELL_REFUSAL.to_owned());
    }
    let hint = idle_hint(app, false).unwrap_or("wait for the current job to finish.");
    Some(format!("Slash commands cannot be queued — {hint}"))
}

/// Why rewind mode, which drops the queue, cannot open now: double-Esc follows typed `/rewind`'s gate.
pub(crate) fn rewind_hint(app: &App) -> Option<&'static str> {
    idle_hint(app, true)
}

/// Whether a typed non-side-channel command such as `/model` would run at once: `submit`'s gates, without deferring or rejecting.
pub(crate) fn accepts_idle_command(app: &App) -> bool {
    !matches!(app.session.status, Status::Starting | Status::Failed)
        && !shell_in_flight(app)
        && idle_hint(app, false).is_none()
}

/// Why a non-side-channel command cannot run now; a paused queue holds back only those that drop it.
fn idle_hint(app: &App, drops_queue: bool) -> Option<&'static str> {
    if app.queue.paused && !drops_queue && !working(app) {
        return None;
    }
    reject_hint(app)
}

/// Why a non-side-channel command or a shell command cannot run now.
fn reject_hint(app: &App) -> Option<&'static str> {
    if working(app) {
        return Some("wait for the current job to finish.");
    }
    if app.queue.paused {
        return Some("send the held prompts with Enter or remove them first.");
    }
    (!app.queue.is_empty()).then_some("wait for the current job to finish.")
}

/// A turn, a compaction or an agent install is running.
fn working(app: &App) -> bool {
    matches!(app.session.status, Status::Generating { .. })
        || app.compacting
        || app.agents.installing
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

/// Escape while a turn runs: cancel the active turn,
/// drop the loading spinner, and mount the local interrupt marker. A turn the
/// server has not started yet has no id: interrupt it once it starts.
pub fn interrupt_turn(app: &mut App, client: &Arc<Client>) {
    let unstarted = app.session.active_turn_id.is_none();
    app.set_status(Status::Ready);
    if unstarted && crate::message_queue::interrupt_pending(app) {
        return;
    }
    crate::telemetry::user_cancelled_action(app, "interrupt_agent");
    // Before any answer, the prompt comes back to the input instead of leaving a marker.
    if !crate::rewind::take_back_on_interrupt(app, unstarted) {
        let marker = new_message_id();
        local::add_interrupt(&mut app.view.transcript, &marker);
        // A `/retry` of the interrupted turn replaces the marker with its reply.
        super::retry::track_interrupt(app, marker);
    }
    if unstarted {
        crate::message_queue::interrupt_on_start(app);
        return;
    }
    send_interrupt(app, client);
}

/// Ask the server to interrupt the active turn, which the client stops tracking.
pub fn send_interrupt(app: &mut App, client: &Arc<Client>) {
    let (Some(session_id), Some(turn_id)) = (
        app.session.session_id.clone(),
        app.session.active_turn_id.take(),
    ) else {
        return;
    };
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

/// Prepare the prompt (mentions, auto-title) then start the turn. When
/// `injected` is true, use `turn/start` with `injected=true` so the projection
/// suppresses the user-message entry.
pub(super) async fn start_turn(
    client: Arc<Client>,
    session_id: String,
    prompt: QueuedPrompt,
    telemetry: Option<TelemetrySender>,
) {
    let _ = start_turn_with(client, session_id, prompt, false, telemetry).await;
}

/// Like `start_turn` but marks the prompt as injected (as `/retry` does).
/// Returns the request outcome so the caller can recover the busy state when
/// the RPC never reaches the server.
pub(super) async fn start_injected_turn(
    client: Arc<Client>,
    session_id: String,
    prompt: QueuedPrompt,
) -> anyhow::Result<()> {
    start_turn_with(client, session_id, prompt, true, None).await
}

async fn start_turn_with(
    client: Arc<Client>,
    session_id: String,
    prompt: QueuedPrompt,
    injected: bool,
    telemetry: Option<TelemetrySender>,
) -> anyhow::Result<()> {
    if injected {
        let params = TurnStartParams {
            idempotency_key: Some(prompt.message_id.clone()),
            session_id,
            message: vec![ContentBlock::Text {
                text: prompt.text.clone(),
            }],
            injected: true,
            client_user_message_id: Some(prompt.message_id),
            auto_title: None,
            user_display_content: None,
            mention_stats: None,
        };
        let value = serde_json::to_value(params)?;
        client.request(method::TURN_START, value).await.map(|_| ())
    } else {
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
            return Ok(());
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
            return Ok(());
        };
        let _ = client.request(method::TURN_ENQUEUE, value).await;
        Ok(())
    }
}

pub fn new_message_id() -> String {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    format!("rs-{nanos:x}")
}
