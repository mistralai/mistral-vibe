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

/// Run the deferred slash command once nothing holds it back; true when it ran. The event loop calls it after every event.
pub fn flush_pending(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
) -> bool {
    // Nothing was deferred: leave input and completions untouched so a bare
    // Ready does not reopen a dismissed popup.
    let Some(command) = app.pending_command.as_deref().map(parse) else {
        return false;
    };
    if command.is_some_and(|command| must_wait(app, command)) {
        return false;
    }
    let (Some(value), Some(command)) = (app.pending_command.take(), command) else {
        return false;
    };
    replay(app, client, config_tx, command, &value);
    true
}

/// Tab: run the deferred command now, interrupting the turn it waits for; the server holds the queued prompts.
pub fn run_pending_now(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
) -> bool {
    if !tab_runs_pending(app) {
        return false;
    }
    let Some(value) = app.pending_command.take() else {
        return false;
    };
    let Some(command) = parse(&value) else {
        return true;
    };
    if matches!(app.session.status, Status::Generating { .. }) {
        interrupt_turn(app, client);
    }
    replay(app, client, config_tx, command, &value);
    true
}

/// Whether Tab runs the deferred command, as its `Tab to run it now` hint says: Esc on the composer would
/// cancel it, and only a turn or queued prompts hold it, not startup, a goal, a compaction or a shell.
pub fn tab_runs_pending(app: &App) -> bool {
    app.pending_command.is_some()
        && crate::input::composer_reachable(app)
        && crate::input::esc::step(app) == crate::input::esc::Step::CancelCommand
        && !matches!(app.session.status, Status::Starting | Status::Failed)
        && !app.compacting
        && !super::clear::in_flight(app)
        && !app.session.take_back_sent
        && !shell_in_flight(app)
        && !super::compact_queue::goal_running(app)
}

/// Whether `command` waits: the session is starting, or a turn, a goal, a compaction, queued prompts or a shell come first.
fn must_wait(app: &App, command: &str) -> bool {
    let idle_only = !is_side_channel(command);
    matches!(app.session.status, Status::Starting | Status::Failed)
        || app.session.take_back_sent
        || super::clear::in_flight(app)
        || command_hint(app, command).is_some()
        // Between a goal's turns the session looks idle for a moment.
        || (idle_only && (shell_in_flight(app) || super::compact_queue::goal_running(app)))
}

/// Run a deferred command without touching the draft typed since: no clear, no history entry.
fn replay(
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
    ) && reject_while_shell_runs(app, &value)
    {
        return false;
    }
    match classified {
        ClassifiedInput::SlashCommand { command } => {
            // Quitting needs no session: `/exit` takes over at once, as Ctrl+C does.
            if command == "/exit" {
                return dispatch::run_command(app, client, config_tx, command, &value);
            }
            if !is_side_channel(command) && reject_while_shell_runs(app, &value) {
                return false;
            }
            // A busy `/compact` keeps its own queue, a barrier for the prompts typed after it.
            let starting = matches!(app.session.status, Status::Starting);
            if let Some(hint) =
                command_hint(app, command).filter(|_| command == "/compact" && !starting)
            {
                if super::compact_queue::queue(app, &value) {
                    clear_and_remember(app, &value);
                    crate::telemetry::slash_command_used(app, command, "builtin");
                } else {
                    let message = format!("Slash commands cannot be queued — {hint}");
                    reject_input(app, &value, message);
                }
                return false;
            }
            // A command that cannot run yet waits in one slot, replacing the one there, until the session is free.
            if must_wait(app, command) {
                clear_and_remember(app, &value);
                app.pending_command = Some(value);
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
    (app.compacting && waits_for_jobs(command)).then_some("wait for the current job to finish.")
}

/// Why a click or navigation-mode Enter cannot open `/model` or `/thinking` now.
/// A failed session keeps every typed draft without a word; a click and navigation mode say why.
pub(crate) fn model_command_refusal(app: &App) -> Option<String> {
    if matches!(app.session.status, Status::Starting | Status::Failed) {
        return Some("The session is not ready yet; try again in a moment.".to_owned());
    }
    command_hint(app, "/model").map(|hint| format!("Slash commands cannot be queued — {hint}"))
}

/// Why rewind mode, which drops the queue, cannot open now: double-Esc follows typed `/rewind`'s gate.
pub(crate) fn rewind_hint(app: &App) -> Option<&'static str> {
    idle_hint(app, true)
}

/// Whether a typed non-side-channel command such as `/config` would run at once: `submit`'s gates, without deferring or rejecting.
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
    if super::clear::in_flight(app) {
        return Some("wait for the new conversation to start.");
    }
    if working(app) {
        return Some("wait for the current job to finish.");
    }
    if app.queue.paused {
        return Some("send the held prompts with Enter or remove them first.");
    }
    (!app.queue.is_empty()).then_some("wait for the current job to finish.")
}

/// A turn, a compaction or a `/clear` is running.
fn working(app: &App) -> bool {
    matches!(app.session.status, Status::Generating { .. })
        || app.compacting
        || super::clear::in_flight(app)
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
    super::compact_queue::drop_queued(app, client, None);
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
