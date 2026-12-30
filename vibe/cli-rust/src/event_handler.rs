//! Reduce startup and app-server events into UI state.

use std::sync::Arc;

use crate::server::{notification, server_method};
use crate::server::{Client, EntryHead, EntryParams, Notification, PublicTurn};
use serde::Deserialize;
use serde_json::Value;
use tokio::sync::mpsc;

use crate::app::{App, Status};
use crate::cli::StartupResume;
use crate::commands::compact;
use crate::commands::retry;
use crate::commands::submission;
use crate::commands::submission::new_message_id;
use crate::operation;
use crate::session_state::Adopt;
use crate::startup::StartupEvent;
use crate::transcript::local;
use crate::utils::startup_cache;
use crate::utils::text::bounded_message;
use crate::{
    agents, approval, artifacts, completion_manager, config, feedback, mcp, message_queue,
    model_picker, notices, observability, post_ready, question_app, session_exit, sessions_page,
    startup, subagents, todo_tracker, turn_summary, ui,
};

/// Reduce one handshake step.
pub fn apply_startup_event(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
    event: StartupEvent,
) {
    match event {
        StartupEvent::Trust(details) => {
            app.session.trust_prompted = true;
            crate::trust_folders::open(app, *details);
        }
        StartupEvent::Attached(session_id) => {
            app.set_session_id(session_id.clone());
            if app.config_screen.open {
                config::load(session_id, client, config_tx, true);
            }
        }
        StartupEvent::Config(config) => {
            show_startup_config(app, config.settings_only());
            show_dangerous_directory_warning(app);
        }
        StartupEvent::Ready(ready) => apply_ready(app, client, config_tx, *ready),
        StartupEvent::MissingApiKey { .. } => {
            // The wizard is a pre-session surface:
            // the loop exits on this verdict and the entrypoint reruns the
            // wizard, so the reducer only logs.
            tracing::warn!(vibe_boundary = "startup", "missing API key; setup required");
        }
        StartupEvent::ConfigError(message) => {
            let message = format!("Invalid configuration: {message}");
            // The user's config is wrong, not Vibe: not fatal, so not reported.
            tracing::error!(vibe_boundary = "startup", "config error: {message}");
            app.session.startup_error = Some(message);
            app.view.transcript.remove(RESUME_STATUS_ID);
            app.set_status(Status::Failed);
        }
        StartupEvent::Failed(error) => {
            // The handshake already logged it, fatal only for a client bug.
            app.session.startup_error = Some(error);
            app.view.transcript.remove(RESUME_STATUS_ID);
            app.set_status(Status::Failed);
        }
    }
}

/// The auto-resume status row, settled in place once the attach lands.
const RESUME_STATUS_ID: &str = "rs-startup-resume";

/// `--continue`/`--resume <id>` show a resume status while the handshake attaches.
pub fn announce_resume(app: &mut App) {
    if matches!(
        app.session.startup_resume,
        StartupResume::ById(_) | StartupResume::Continue
    ) {
        local::add_progress_status(
            &mut app.view.transcript,
            RESUME_STATUS_ID,
            "Resuming session\u{2026}",
        );
    }
}

/// The risky-folder warning row, removed once the config turns it off.
const DANGEROUS_DIRECTORY_WARNING_ID: &str = "rs-dangerous-directory-warning";

/// The borderless warning mounted at startup when the cwd is a risky folder:
/// from a warm cache before the first frame, else once the server's config lands.
pub fn show_dangerous_directory_warning(app: &mut App) {
    if !app.session.startup_config.show_dangerous_directory_warning
        || app.view.transcript.contains(DANGEROUS_DIRECTORY_WARNING_ID)
    {
        return;
    }
    if let Some(reason) = crate::utils::paths::dangerous_directory_reason() {
        let warning = dangerous_directory_text(&reason);
        local::add_warning(
            &mut app.view.transcript,
            DANGEROUS_DIRECTORY_WARNING_ID,
            &warning,
        );
    }
}

/// The risky-folder warning body for `reason`.
pub fn dangerous_directory_text(reason: &str) -> String {
    format!("⚠ WARNING: {reason}\n\nRunning in this location is not recommended.")
}

/// One detached, non-forced update check after startup, its outcome only written to the update
/// cache. Failures are logged, never surfaced. Replay runs have no PyPI, so
/// the check stays offline there like the other replay-gated subsystems.
fn spawn_background_update_check(enabled: bool) {
    use crate::update_notifier::gateway::UpdateGateway;
    if !enabled || crate::utils::is_replaying() {
        return;
    }
    crate::work::spawn_daemon(async move {
        let repository = crate::update_notifier::cache::FileSystemUpdateCacheRepository;
        let gateway =
            crate::update_notifier::gateway::UpdateCheckGateway::for_project("mistral-vibe").await;
        let now = crate::utils::now_unix();
        let current = env!("CARGO_PKG_VERSION");
        let checked = crate::update_notifier::update::get_update_if_available(
            &gateway,
            current,
            &repository,
            now,
            false,
        )
        .await;
        // A failed cache write never reaches here: it is logged inside.
        if let Err(error) = &checked {
            tracing::warn!("Update check failed: {}", error.message);
        }
        crate::update_notifier::uv_warm::warm_after_check(
            &checked,
            gateway.source(),
            &repository,
            current,
            now,
        )
        .await;
    });
}

/// Settle the auto-resume status with what the attach did; a failure becomes an error row.
fn attach_notice(app: &mut App, attach: startup::Attach) {
    let transcript = &mut app.view.transcript;
    let text = match attach {
        startup::Attach::Started => return transcript.remove(RESUME_STATUS_ID),
        startup::Attach::Resumed(session) => {
            format!("Resumed session {}.", sessions_page::short_id(&session))
        }
        startup::Attach::NoPrevious => "No previous sessions found.".to_owned(),
        startup::Attach::Failed(message) => {
            transcript.remove(RESUME_STATUS_ID);
            let id = submission::new_message_id();
            return local::add_command_error(transcript, &id, &message);
        }
    };
    if !transcript.contains(RESUME_STATUS_ID) {
        local::add_progress_status(transcript, RESUME_STATUS_ID, &text);
    }
    local::settle_status(transcript, RESUME_STATUS_ID, &text);
}

fn apply_ready(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
    ready: startup::Ready,
) {
    let startup::Ready {
        startup_cache,
        config,
        state,
        attach,
        runtime,
        is_cold_start,
        settled,
        prepared,
        absorbed,
    } = ready;
    observability::level::set_config_log_level(config.log_level.as_deref());
    let mut tags = app.session.server_mode.tags();
    tags.insert("entrypoint".to_owned(), "vibe-rs".to_owned());
    observability::sentry::apply_ready_gate(config.crash_reports_enabled, tags);
    let state = match serde_json::from_value::<crate::server::PublicSessionState>(state) {
        Ok(state) => state,
        Err(error) => {
            app.session.startup_error = Some(format!("invalid session state: {error}"));
            app.set_status(Status::Failed);
            return;
        }
    };
    app.session.shell_syntax = client.shell_syntax();
    crate::terminal_notifier::configure(app, &runtime);
    let title = runtime["sessionLog"]["title"].as_str();
    let title = title.or(state.session.title.as_deref()).unwrap_or("");
    app.terminal_notifier.set_default_title(title);
    app.subagents.status_list_enabled = startup::read_show_subagent_status_list(&runtime);
    app.artifacts_modal.enabled = startup::read_pr_monitoring(&runtime);
    app.config_screen.sandbox_available = startup::read_sandbox_available(&runtime);
    app.view.sticky_prompt_enabled = startup::read_enable_sticky_prompt(&runtime);
    app.user_hints
        .set_enabled(startup::read_enable_user_hints(&runtime));
    app.view.collapse_turn_details = startup::read_collapse_turn_details(&runtime);
    app.quit.ask_confirmation_on_exit = startup::read_ask_confirmation_on_exit(&runtime);
    // Later picker resumes resend this config, so it must keep naming the
    // settled worktree, not the checkout the run started in. Parking must land
    // before the config apply queues a deferred index start, so that start
    // builds at the settled worktree, not the checkout it left.
    if let Some(cwd) = settled {
        app.session.agent_config.cwd = Some(cwd.clone());
        if !app.completion.files.running() {
            app.completion.files.park(std::path::PathBuf::from(cwd));
        }
    }
    crate::vim::apply_runtime(app, &runtime);
    apply_final_startup_config(app, startup_cache);
    show_dangerous_directory_warning(app);
    app.view
        .transcript
        .set_show_reasoning(startup::read_show_thinking_nodes(&runtime));
    sync_session_log(app, &runtime);
    // Prompts typed while starting belong to no session yet: they wait for this one or the page's.
    let held = message_queue::take_held(app);
    crate::session_state::adopt(app, client, &state, Adopt::Replace);
    message_queue::append_held(app, held);
    if matches!(attach, startup::Attach::Resumed(_)) {
        app.session.session_persisted |= app.session.session_log_enabled;
    }
    app.session.tokens = startup::read_tokens(&runtime);
    app.subagents.main_tokens = app.session.tokens;
    app.session.context_reading = app.session.tokens.0;
    app.session.stats = crate::utils::json::read(&runtime["runtime"]["stats"]);
    // This run's `--worktree` verdict (the announce), pinned apart from the
    // session's own tracking: a resumed session's restored effect carries the
    // original run's `created`, and reuse must stay non-cleaning.
    app.session.prepared_worktree = prepared;
    // Snapshot the usage baseline once the session attaches.
    app.session.usage_baseline = Some(session_exit::current_usage(app));
    app.completion.skills = startup::read_skills(&runtime);
    app.voice.mode_enabled = config.voice_mode_enabled;
    app.voice.transcription = config.transcription;
    crate::narrator_manager::apply_runtime(app, &runtime);
    model_picker::apply_runtime(app, &runtime);
    crate::thinking_picker::apply_runtime(app, &runtime);
    agents::apply_runtime(app, &runtime);
    agents::flush_pending(app, client);
    mcp::show_post_init_notices(app, &runtime);
    crate::skills_browser::notify_updates(app, client, &runtime);
    notices::show_config_issues(app, &runtime);
    crate::tmux_hint::show(app);
    // `--resume` without an id opens the Sessions page: the prompt waits for
    // the session the user opens, or is dropped when they leave the page. The
    // page is known before the banners mount, so what's new waits for a fresh
    // session instead of being marked seen behind the page.
    let page = matches!(app.session.startup_resume, StartupResume::Picker);
    if page {
        app.session.resume_picker_shown = true;
    }
    app.session.fresh_for_oidc_migration = matches!(attach, startup::Attach::Started)
        && app.session.startup_resume == StartupResume::None
        && !page
        && !app.view.transcript.has_server_entries()
        && app
            .session
            .initial_prompt
            .as_deref()
            .is_none_or(|prompt| prompt.is_empty())
        && app.queue.is_empty()
        && app.waiting.is_empty();
    startup::banners::mount(app, &runtime, client);
    // Read the what's-new gate inside mount before scheduling the update
    // check; keeping the spawn after mount preserves that ordering.
    // ADR 0015: apply the live trust policy before the check's gateway
    // builds its client.
    crate::update_notifier::gateway::configure_tls_trust(config.enable_system_trust_store);
    spawn_background_update_check(config.enable_update_checks);
    post_ready::fetch(app, client);
    artifacts::fetch(app, client);
    sessions_page::leases::subscribe(app, client);
    sessions_page::server_ready(app, client);
    crate::storage_panel::startup::read(app, client);
    completion_manager::refresh(app);
    adopt_active_turn(app, &state);
    // What the settle wait absorbed and the session events kept since land past the state, before
    // first paint: the footer lands on the worktree.
    crate::resync::started(app, client, &state, absorbed);
    approval::show_pending(app);
    question_app::show_pending(app);
    if page {
        app.session.startup_resume = StartupResume::None;
        sessions_page::open(app, client, sessions_page::Trigger::Startup);
    }
    record_startup(app, &attach, is_cold_start);
    crate::shared_server::telemetry::record(app);
    attach_notice(app, attach);
    // The startup page owns the startup: held prompts wait for the session the
    // user opens or keeps, and the positional one is dropped when they leave.
    app.session.held_for_picker = page;
    if !page {
        message_queue::flush_pending(app, client);
        process_initial_prompt(app, client);
    }
    // Prompts typed while starting are queued turns: they go first, then the waiting actions in order.
    crate::commands::waiting::flush(app, client, config_tx);
}

/// Startup telemetry, sent once. `teleport_on_start` stays in the event schema
/// after the feature's removal and is always `false`; `session_init_duration_ms`
/// stays null since the server does not report it to this client.
fn record_startup(app: &mut App, attach: &startup::Attach, is_cold_start: bool) {
    let install_source = crate::update_notifier::cache::cached_source();
    crate::telemetry::install::record_version_update(app);
    let properties = crate::telemetry::bmap(serde_json::json!({
        "install_source": install_source,
        "agent_ready_duration_ms": startup::agent_ready_duration_ms(),
        "session_init_duration_ms": Value::Null,
        "has_initial_prompt": app.session.initial_prompt.as_deref().is_some_and(|p| !p.is_empty()),
        "teleport_on_start": false,
        "show_resume_picker": app.session.resume_picker_shown,
        "is_resuming_session": matches!(attach, startup::Attach::Resumed(_)),
        "prompt_for_workspace_trust": app.session.trust_prompted,
        "is_cold_start": is_cold_start,
        "mouse_capture": app.session.startup_config.enable_mouse_capture,
        "vim_keybindings": app.vim.enabled,
        "app_server_mode": app.session.server_mode.name(),
        "app_server_reason": app.session.server_mode.reason(),
        "environment": crate::telemetry::environment::properties(),
    }));
    app.session.startup_telemetry = Some(properties);
    flush_startup_telemetry(app);
}

/// Send the held `vibe.startup` once the first frame exists: a `--worktree` run
/// replays `Ready` before its first draw.
pub fn flush_startup_telemetry(app: &mut App) {
    let Some(first_frame) = startup::first_frame_duration_ms() else {
        return;
    };
    let Some(mut properties) = app.session.startup_telemetry.take() else {
        return;
    };
    properties.insert("first_frame_duration_ms".into(), first_frame.into());
    crate::telemetry::record(app, crate::telemetry::event::STARTUP, properties);
}

/// Send the positional `vibe <prompt>` argument into the session once, as a plain prompt.
pub fn process_initial_prompt(app: &mut App, client: &Arc<Client>) {
    // An empty prompt is dropped.
    if let Some(prompt) = app
        .session
        .initial_prompt
        .take()
        .filter(|prompt| !prompt.is_empty())
    {
        message_queue::enqueue_prompt(app, client, prompt);
    }
}

/// Record a new context reading: one that drops to zero was reset (an automatic compaction),
/// not measured.
pub fn note_context_reading(app: &mut App, current: u64) {
    app.session.context_unmeasured = match current {
        0 => app.session.context_unmeasured || app.session.context_reading > 0,
        _ => false,
    };
    app.session.context_reading = current;
}

/// Reduce a `runtime` value (`{runtime: {...}}`) into UI state: the startup
/// config projection, the `/model` picker snapshot and the agent list. Shared by
/// `runtime/updated` and the `config/write` response committed from the model picker.
pub fn apply_runtime_value(app: &mut App, runtime: &Value) {
    crate::terminal_notifier::configure(app, runtime);
    app.subagents.status_list_enabled = startup::read_show_subagent_status_list(runtime);
    app.artifacts_modal.enabled = startup::read_pr_monitoring(runtime);
    app.config_screen.sandbox_available = startup::read_sandbox_available(runtime);
    app.view.sticky_prompt_enabled = startup::read_enable_sticky_prompt(runtime);
    app.user_hints
        .set_enabled(startup::read_enable_user_hints(runtime));
    let collapse = startup::read_collapse_turn_details(runtime);
    // Turned on under a bulk-unfolded Ctrl+O state, the new groups open unfolded too.
    if collapse && !app.view.collapse_turn_details && !app.view.tools_collapsed {
        app.view.expanded.extend(app.view.transcript.details_keys());
    }
    app.view.collapse_turn_details = collapse;
    app.quit.ask_confirmation_on_exit = startup::read_ask_confirmation_on_exit(runtime);
    crate::vim::apply_runtime(app, runtime);
    let show_thinking = startup::read_show_thinking_nodes(runtime);
    app.view.transcript.set_show_reasoning(show_thinking);
    app.subagents.transcripts.set_show_reasoning(show_thinking);
    subagents::refresh(app);
    let narrator_enabled = app.session.startup_config.narrator_enabled;
    let version = app.session.startup_config.server_version.clone();
    if let Some(config) = startup_cache::StartupConfig::from_runtime(&version, runtime) {
        apply_final_startup_config(app, config);
    }
    crate::voice_app::apply_runtime(app, runtime);
    crate::narrator_manager::apply_runtime(app, runtime);
    if narrator_enabled != app.session.startup_config.narrator_enabled {
        turn_summary::cancel(app);
    }
    app.completion.skills = startup_cache::read_skills(runtime);
    model_picker::apply_runtime(app, runtime);
    crate::thinking_picker::apply_runtime(app, runtime);
    agents::apply_runtime(app, runtime);
    app.session.runtime = runtime.clone();
    sync_session_log(app, runtime);
    app.session.stats = crate::utils::json::read(&runtime["runtime"]["stats"]);
    completion_manager::refresh(app);
    mcp::apply_runtime(app, runtime);
}

/// Sync session-logging state from a `runtime` snapshot (`sessionLog.{enabled,persisted}`).
fn sync_session_log(app: &mut App, runtime: &Value) {
    if let Some(enabled) = runtime
        .pointer("/sessionLog/enabled")
        .and_then(Value::as_bool)
    {
        app.session.session_log_enabled = enabled;
        if !enabled {
            app.session.session_persisted = false;
        }
    }
    if let Some(persisted) = runtime
        .pointer("/sessionLog/persisted")
        .and_then(Value::as_bool)
    {
        app.session.session_persisted = app.session.session_log_enabled && persisted;
    }
}

/// Apply a mutation response's `runtime` when it carries one.
pub fn apply_response_runtime(app: &mut App, response: &Value) {
    if response.get("runtime").is_some_and(Value::is_object) {
        apply_runtime_value(app, response);
        notices::show_updated_config_warnings(app, response);
    }
}

fn apply_final_startup_config(app: &mut App, config: startup_cache::StartupConfig) {
    if let Err(err) = config.update_cache() {
        tracing::warn!(%err, "failed to update startup config cache");
    }
    show_startup_config(app, config);
}

fn show_startup_config(app: &mut App, config: startup_cache::StartupConfig) {
    app.session.startup_config = config;
    if !app.session.startup_config.show_dangerous_directory_warning {
        app.view.transcript.remove(DANGEROUS_DIRECTORY_WARNING_ID);
    }
    crate::tmux_hint::refresh(app);
    ui::theme::set_active(&app.session.startup_config.theme);
    app.session.tokens.1 = app.session.startup_config.context_window;
    app.completion
        .skills
        .clone_from(&app.session.startup_config.skills);
    agents::show_startup_agents(app, &app.session.startup_config.clone());
    app.view
        .banner
        .sync_model_variant(&app.session.startup_config);
    crate::utils::file_index::reconcile(
        &mut app.completion.files,
        &app.session.startup_config,
        app.session.cwd.as_deref(),
    );
    completion_manager::refresh(app);
}

/// A live reasoning row, loop prompt or turn's details start with the bulk fold state.
fn expand_live_foldable(app: &mut App, entry: &EntryHead) {
    if app.view.tools_collapsed {
        return;
    }
    let Some(id) = entry.id.as_deref() else {
        return;
    };
    let transcript = &app.view.transcript;
    let unfolded = match transcript.is_reasoning(id) {
        true => Some(id.to_owned()),
        false => (transcript.loop_prompt_of(id).map(str::to_owned)).or_else(|| {
            (app.view.collapse_turn_details)
                .then(|| transcript.details_key(id))
                .flatten()
        }),
    };
    if let Some(unfolded) = unfolded {
        app.view.expanded.insert(unfolded);
        app.view.transcript_cache.invalidate_layout();
    }
}

/// A settled todo effect replaces the pinned list.
fn record_todos(app: &mut App, raw: Option<&Value>) {
    let Some(todos) = raw.and_then(todo_tracker::todos_from_entry) else {
        return;
    };
    app.todo_tracker.record(todos);
}

/// The stored entry an update points at, cloned out before `record_todos` takes `&mut app`.
fn updated_entry_raw(app: &App, params: &EntryParams) -> Option<Value> {
    let id = params.entry_id.as_deref()?;
    app.view.transcript.entry_raw(id).cloned()
}

fn sync_loading_label(app: &mut App, params: &EntryParams) {
    if !matches!(app.session.status, Status::Generating { .. }) || beside_turn(app, params) {
        return;
    }
    let entry = &params.entry;
    match entry.entry_type() {
        Some("reasoning") => {
            app.view
                .loading
                .set_label(ui::loading::THINKING_LOADING_STATUS);
        }
        // Hook notices steer the loading status; other detail kinds
        // leave it untouched, so nothing else resets it here.
        Some("notice") => match entry.detail_kind() {
            Some("hook_started") => {
                let name = entry.detail.hook_name.as_deref().unwrap_or_default();
                app.view
                    .loading
                    .set_label(format!("Running hook {name}").trim_end());
            }
            Some("hook_completed") => {
                app.view
                    .loading
                    .set_label(ui::loading::DEFAULT_LOADING_STATUS);
            }
            _ => {}
        },
        // A starting call shows its `statusText`; a settled one hands the label
        // to a call still running, else the default.
        Some("effect") => {
            if entry.generation_status.as_deref() == Some("in_progress") {
                let status = entry.detail.display.status_text.as_deref();
                app.view.loading.set_label(status.unwrap_or_default());
            } else {
                restore_loading_label(app);
            }
        }
        _ => {
            // An `entryUpdated` patch carries no entry; the merged effect still
            // re-states its label while it runs.
            let id = params.entry_id.as_deref().unwrap_or("");
            match app.view.transcript.effect_loading_status(id) {
                Some((status, false)) => app.view.loading.set_label(&status),
                _ => restore_loading_label(app),
            }
        }
    }
}

/// A turnless effect is a `!` command run beside the turn: it leaves the turn's label alone.
fn beside_turn(app: &App, params: &EntryParams) -> bool {
    let id = params.entry_id.as_deref().or(params.entry.id.as_deref());
    id.and_then(|id| app.view.transcript.entry_raw(id))
        .is_some_and(|raw| raw["type"] == "effect" && raw["turnId"].is_null())
}

/// Any other row (a settled call, a steer, a reply) shows a running call's `statusText`, else the default.
fn restore_loading_label(app: &mut App) {
    let label = (app.session.active_turn_id.as_deref())
        .and_then(|turn| app.view.transcript.live_status_text(turn))
        .unwrap_or(ui::loading::DEFAULT_LOADING_STATUS)
        .to_owned();
    app.view.loading.set_label(&label);
}

/// Pick up the turn a session state reports as still running, so the loader
/// shows and Esc interrupts it; an idle session lands `Ready`.
pub fn adopt_active_turn(app: &mut App, state: &crate::server::PublicSessionState) {
    let active_turn_id = state
        .session
        .status
        .as_ref()
        .and_then(|status| status.active_turn_id.clone());
    app.set_active_turn(active_turn_id.clone());
    if active_turn_id.is_none() {
        crate::thinking_picker::turn_ended(app);
        app.set_status(Status::Ready);
        return message_queue::follow(app);
    }
    // `set_status` keeps a running loader, but the resumed turn is not the one
    // it timed (the picker can open over a generating session): start afresh,
    // still waiting on the user while a delivered callback is open or queued.
    let action_required = app
        .callback_waiting()
        .then(|| app.view.loading.action_required().map(str::to_owned))
        .flatten();
    let since = crate::clock::now();
    app.set_status(Status::Generating { since });
    app.restart_loading();
    crate::turn_tokens::start(app, true);
    if let Some(label) = action_required {
        app.view.loading.begin_action_required(&label);
    }
    app.session.status = Status::Generating { since };
    app.user_hints
        .on_turn_started(active_turn_id.as_deref(), since);
    let label = active_turn_id
        .as_deref()
        .and_then(|turn| app.view.transcript.live_status_text(turn))
        .map(str::to_owned);
    if let Some(status) = label {
        app.view.loading.set_label(&status);
    }
}

fn is_foreign_session_id(app: &App, params: &Value) -> bool {
    let Some(session_id) = params["sessionId"].as_str() else {
        return false;
    };
    app.session
        .session_id
        .as_deref()
        .is_some_and(|current| current != session_id)
}

fn is_foreign_handoff(app: &App, params: &Value) -> bool {
    let Some(old_session_id) = params["oldSessionId"].as_str() else {
        return false;
    };
    app.session
        .session_id
        .as_deref()
        .is_some_and(|current| current != old_session_id)
}

fn is_foreign_session_notification(app: &App, event: &Notification) -> bool {
    if matches!(
        event.method.as_str(),
        notification::SESSION_COMPACTED | notification::SESSION_CONTEXT_CLEARED
    ) {
        return is_foreign_handoff(app, &event.params);
    }
    is_session_event(event) && is_foreign_session_id(app, &event.params)
}

/// An event of the session a `/clear` in flight replaces, handoffs included: the
/// screen already shows the new conversation, and a refused clear reads the session again.
fn replaced_by_clear(app: &App, event: &Notification) -> bool {
    let key = match event.method.as_str() {
        notification::SESSION_COMPACTED | notification::SESSION_CONTEXT_CLEARED => "oldSessionId",
        _ if is_session_event(event) => "sessionId",
        _ => return false,
    };
    event.params[key]
        .as_str()
        .is_some_and(|session_id| crate::commands::clear::replaces(app, session_id))
}

/// An event addressed to one session, which only that session's view applies.
fn is_session_event(event: &Notification) -> bool {
    matches!(
        event.method.as_str(),
        notification::HISTORY_ENTRY_ADDED
            | notification::HISTORY_ENTRY_UPDATED
            | notification::TURN_STARTED
            | notification::TURN_COMPLETED
            | notification::TURN_QUEUE_UPDATED
            | notification::SESSION_STATS_UPDATED
            | notification::SESSION_SNAPSHOT
            | notification::CHILD_SESSION_UPDATED
            | notification::ARTIFACTS_CREATED
            | notification::ARTIFACTS_UPDATED
            | notification::ARTIFACTS_DISMISSED
    )
}

/// Apply one notification, or return `false` when the event loop must retain it.
pub fn apply_notification(app: &mut App, client: &Arc<Client>, event: &Notification) -> bool {
    apply(app, client, event, true)
}

/// Apply a notification the resync or startup gate held after it was received, once its read
/// answered. A child stop is not applied to questions again: on receipt it closed those asked
/// before it, and one asked since is newer.
pub(crate) fn apply_held_notification(
    app: &mut App,
    client: &Arc<Client>,
    event: &Notification,
) -> bool {
    apply(app, client, event, false)
}

/// Apply `event`, `received` now rather than replayed from the resync or startup gate.
fn apply(app: &mut App, client: &Arc<Client>, event: &Notification, received: bool) -> bool {
    if event.method == notification::CONNECTION_RESYNC {
        crate::resync::on_resync(app, client);
        return true;
    }
    question_app::note_event(app, &event.params);
    if matches!(
        event.method.as_str(),
        notification::HISTORY_ENTRY_ADDED | notification::HISTORY_ENTRY_UPDATED
    ) {
        question_app::on_history_entry_updated(app, event.params.get("entry"), &event.params);
    }
    if received && event.method == notification::CHILD_SESSION_UPDATED {
        question_app::on_child_session_updated(app, &event.params);
    }
    if crate::resync::intercept(app, client, event) {
        return true;
    }
    // Lease updates apply pre-Starting: the startup resume picker is open while
    // the engine comes up, and its locks must not miss them.
    if event.method == notification::SESSION_LEASE_UPDATED {
        sessions_page::leases::on_updated(app, client, &event.params);
        return true;
    }
    if event.method == notification::STORAGE_USAGE_UPDATED {
        crate::storage_panel::on_updated(app, &event.params);
        return true;
    }
    if event.method == notification::STORAGE_LEFTOVERS_CLEAN_PROGRESS {
        crate::storage_panel::on_clean_progress(app, &event.params);
        return true;
    }
    if event.method == notification::SESSION_LEASE_ENDED {
        sessions_page::leases::on_ended(app);
        return true;
    }
    if event.method == notification::REPLAY_DRAINED {
        if let Some(id) = event.params["requestId"].as_u64() {
            client.mark_replay_drained(id);
        }
        return true;
    }
    if event.method == notification::REPLAY_FENCE {
        crate::replay_fence::note();
        return true;
    }
    // Queued even during startup: a resumed turn's open callbacks arrive then.
    if event.method == server_method::CALLBACK_CALL {
        if app.departed_session(event.params["callback"]["sessionId"].as_str()) {
            return true;
        }
        match event.params["callback"]["detail"]["kind"].as_str() {
            Some("approval") => return approval::on_callback_call(app, &event.params),
            Some("user_input") => return question_app::on_callback_call(app, &event.params),
            _ => {}
        }
    }
    if event.method == notification::SESSION_UPDATED {
        if is_foreign_session_id(app, &event.params) {
            return true;
        }
        if let Some(patch) = event.params.get("patch") {
            crate::worktree::track_patch(app, patch);
            // A subagent's own loops are not this session's.
            if event.params["sessionId"].as_str() == app.session.session_id.as_deref() {
                crate::loops::track_patch(app, patch);
            }
        }
        if let Some(title) = crate::terminal_notifier::updated_title(&event.params) {
            app.terminal_notifier.set_default_title(title);
        }
        crate::goal::track_patch(app, &event.params);
        return true;
    }
    // The replaced session's dialogs close when the clear lands (`clear::confirmed`),
    // or are read again with the session when it is refused.
    if replaced_by_clear(app, event) {
        return true;
    }
    if is_foreign_session_notification(app, event) {
        if event.method == notification::HISTORY_ENTRY_UPDATED {
            approval::on_history_entry_updated(app, None, &event.params);
        } else if event.method == notification::HISTORY_ENTRY_ADDED {
            approval::on_history_entry_updated(app, event.params.get("entry"), &event.params);
        } else if event.method == notification::CHILD_SESSION_UPDATED {
            sessions_page::adopt::on_foreign_child(app, &event.params);
        }
        return true;
    }
    match event.method.as_str() {
        notification::HISTORY_ENTRY_ADDED => {
            let params = EntryParams::read(&event.params);
            let entry = &params.entry;
            if entry.detail_kind() == Some("session_title_updated") {
                if let Some(title) = &entry.detail.title {
                    app.terminal_notifier.set_default_title(title);
                }
            }
            if let Some(entry_id) = &entry.id {
                crate::commands::shell::apply_started(app, client, entry_id);
            }
            if entry_finishes_reasoning(entry) {
                app.view.transcript.settle_reasoning();
            }
            message_queue::steering_history_added(app, client, &event.params);
            retry::on_entry_added(app, entry);
            app.view.transcript.add(&event.params);
            crate::program_status::shell_history_updated(app);
            crate::worktree::track_entry(app, &event.params);
            record_todos(app, event.params.get("entry"));
            expand_live_foldable(app, entry);
            sync_loading_label(app, &params);
            turn_summary::track_narrator_added(app, &event.params, entry);
            if let Some(entry) = event.params.get("entry") {
                crate::turn_tokens::on_added(app, entry);
                approval::on_history_entry_updated(app, Some(entry), &event.params);
                subagents::remember_parent_instruction_from_entry(app, entry);
            }
        }
        notification::HISTORY_ENTRY_UPDATED => {
            let params = EntryParams::read(&event.params);
            app.view.transcript.update(&event.params);
            crate::program_status::shell_history_updated(app);
            crate::worktree::track_entry(app, &event.params);
            // The wire patch carries no entry; the stored one is post-patch.
            let entry = updated_entry_raw(app, &params);
            approval::on_history_entry_updated(app, entry.as_ref(), &event.params);
            record_todos(app, entry.as_ref());
            sync_loading_label(app, &params);
            turn_summary::track_narrator_updated(app, &event.params);
            crate::turn_tokens::on_patch(app, &event.params);
            if let Some(entry) = entry {
                subagents::remember_parent_instruction_from_entry(app, &entry);
            }
        }
        notification::SESSION_SNAPSHOT => {
            if let Some(state) = event.params.get("state") {
                if let Ok(state) = crate::server::PublicSessionState::deserialize(state) {
                    // A handoff adopts another harness session and replaces what is shown.
                    let same_session =
                        app.session.session_id.as_deref() == Some(state.session.id.as_str());
                    let mode = match same_session {
                        true => Adopt::Live,
                        false => Adopt::Replace,
                    };
                    crate::session_state::adopt(app, client, &state, mode);
                }
            }
        }
        notification::TURN_STARTED => {
            notices::close_startup(app);
            if app.session.session_log_enabled {
                app.session.session_persisted = true;
            }
            let turn = PublicTurn::read(&event.params);
            crate::goal::turn_started(app, turn.id.clone(), turn.queue_item_id.is_some());
            let queue_item_id = turn.queue_item_id.as_deref();
            let unqueued = !queue_item_id.is_some_and(|id| message_queue::holds(app, id));
            let retrying = operation::take_retry(app, turn.id.as_deref(), unqueued);
            app.set_active_turn(turn.id.clone());
            let interrupt = message_queue::take_cancel(app, queue_item_id, retrying);
            message_queue::settle_promotion(app, queue_item_id);
            // A take-back belongs to the turn it interrupts, never to a later one:
            // any other start gives it up and mounts the marker it skipped.
            if !interrupt {
                crate::rewind::give_up_take_back(app);
            }
            if let Some(queue_item_id) = turn.queue_item_id {
                if message_queue::turn_started(app, client, &queue_item_id) {
                    feedback::maybe_show(app, client, app.session.session_id.clone());
                }
            }
            let since = crate::clock::now();
            app.set_status(Status::Generating { since });
            crate::turn_tokens::start(app, false);
            // An unsolicited turn ends the previous turn's open data, drops
            // whatever summary it still had in flight, and opens a fresh one.
            turn_summary::on_turn_end(app, client);
            turn_summary::cancel(app);
            turn_summary::on_turn_start(app, "");
            // The user interrupted this turn before it started.
            if interrupt {
                app.set_status(Status::Ready);
                submission::send_interrupt(app, client);
            } else {
                app.user_hints
                    .on_turn_started(app.session.active_turn_id.as_deref(), since);
            }
        }
        // The server promotes the next queued prompt itself: the loader keeps
        // running until it starts, or goes idle when the queue holds it.
        notification::TURN_COMPLETED => {
            let turn = PublicTurn::read(&event.params);
            let status = turn.status();
            let context = if status == Some("failed") {
                crate::terminal_notifier::NotificationContext::Failed
            } else {
                crate::terminal_notifier::NotificationContext::Complete
            };
            // A failed or interrupted turn finalizes the open live group, and so
            // does one a hook ended without an answer to close it; a
            // successful one leaves it spinning.
            if matches!(status, Some("failed" | "interrupted")) || turn.hook_answer().is_some() {
                app.view.transcript.finalize_tool_group();
            }
            // A user's prompt the server skipped without echoing it was hidden by a hook.
            if turn.skip_reason.is_some() && turn.queue_item_id.is_some() {
                local::drop_unconfirmed_prompts(&mut app.view.transcript, turn.id.as_deref());
            }
            app.view.transcript.settle_reasoning();
            app.view.transcript.settle_compactions(None);
            app.set_active_turn(None);
            // A `/retry` turn that ends without a start we saw ends its operation and its interrupt too.
            if operation::take_retry(app, turn.id.as_deref(), false) {
                message_queue::drop_unqueued_cancel(app);
            }
            app.session.interrupted_turn = None;
            // The server applies held picks at every turn boundary, an auto-continued one included.
            crate::thinking_picker::turn_ended(app);
            crate::rewind::turn_settled(app, client, turn.id.as_deref(), status);
            app.user_hints.clear_working();
            if retry::auto_continue_incomplete_stream(app, client, &turn) {
                return true;
            }
            message_queue::turn_completed(app, client, turn.queue_item_id.as_deref());
            settle_turn_end(app, client, &turn);
            // Another queued turn follows: no completion yet, and no idle flicker. A running `!` takes the line until it starts.
            let more = status != Some("interrupted")
                && message_queue::runs_next(app)
                && !crate::commands::gate::shell_in_flight(app);
            if !more {
                app.set_status(Status::Ready);
            }
            // A failure feeds the summary its error, unless it auto-retries
            // (`incomplete_stream` with no queued work); an interrupt drops the
            // data entirely; then the summary is requested.
            let interrupted = match status {
                Some("failed") if !turn_summary::retries_incomplete_stream(app, &turn) => {
                    turn_summary::on_turn_error(app, &turn_summary::turn_error_message(&turn));
                    false
                }
                Some("interrupted") => {
                    turn_summary::on_turn_cancel(app);
                    true
                }
                _ => false,
            };
            turn_summary::on_turn_end(app, client);
            // The turn spent usage; a rate limit may mean the allowance ran out.
            let rate_limited = turn.error_code() == Some("rate_limit");
            crate::usage_gauge::refresh(app, client, rate_limited);
            // A hook that skipped the turn before the agent did anything blocked
            // the message: it reports nothing of its own to the terminal.
            let hook_skipped = status == Some("completed")
                && turn.skip_reason.is_some()
                && turn
                    .id
                    .as_deref()
                    .is_some_and(|id| !app.view.transcript.turn_has_agent_activity(id));
            if interrupted {
                app.terminal_notifier.drop_run_report();
                app.terminal_notifier
                    .remember_completion(crate::program_status::ProgramState::Idle);
            } else if !hook_skipped {
                app.terminal_notifier.record_run(context);
            }
            if !interrupted {
                crate::terminal_notifier::report_run(app);
            }
        }
        notification::TURN_QUEUE_UPDATED => {
            if let Some(queue) = event.params.get("queue") {
                message_queue::sync(app, client, queue);
            }
            // A queue the server paused leaves the session idle.
            crate::terminal_notifier::report_run(app);
        }
        notification::SESSION_STATS_UPDATED => {
            let stats: crate::server::SessionStats =
                crate::utils::json::read(&event.params["stats"]);
            let current = stats.context_tokens;
            let max = event.params["contextWindow"].as_u64().unwrap_or(0);
            note_context_reading(app, current);
            // The context progress masks the session budget with
            // the viewed child's own context usage while a subagent is viewed.
            app.subagents.main_tokens = (current, max);
            if app.subagents.viewed_subagent_id.is_none() {
                app.session.tokens = (current, max);
            }
            crate::turn_tokens::on_stats(app, stats.session_completion_tokens);
            app.session.stats = stats;
            app.session.stats_generation = app.session.stats_generation.wrapping_add(1);
            // The `/context` app, when open, re-reads so its estimates follow the new reading.
            crate::context_app::refresh(app, client);
        }
        notification::ARTIFACTS_CREATED
        | notification::ARTIFACTS_UPDATED
        | notification::ARTIFACTS_DISMISSED => {
            if let Some(artifact) = event.params.get("artifact") {
                if let Ok(artifact) = crate::server::PublicSessionArtifact::deserialize(artifact) {
                    artifacts::on_notification(app, client, &event.method, artifact);
                }
            }
        }
        notification::SESSION_COMPACTED => {
            compact::apply_compacted_notification(app, client, &event.params);
        }
        // A child session update upserts the child, announces its ready or
        // failed transition, and coalesce the viewed child's transcript refresh.
        notification::CHILD_SESSION_UPDATED => {
            if let Ok(params) = crate::server::ChildSessionUpdatedParams::deserialize(&event.params)
            {
                let session = params.child_session.clone();
                app.subagents.replace_child_session(params.child_session);
                let announced = app.subagents.transcripts.announce_transition(&session);
                if app.subagents.viewed_subagent_id.as_deref() == Some(session.id.as_str()) {
                    if announced {
                        subagents::anchor(app);
                    }
                    subagents::refresh_context_progress(app);
                    // The open `/context` app reads the viewed child, so it follows its updates too.
                    crate::context_app::refresh(app, client);
                    subagents::schedule_refresh(app);
                }
                subagents::refresh(app);
            }
        }
        // A cleared context resets the subagent views; the replacement is the
        // live session from here on, or every later notification reads as foreign.
        notification::SESSION_CONTEXT_CLEARED => {
            if let Some(state) = compact::handoff_state(&event.params) {
                crate::session_state::adopt(app, client, &state, Adopt::Handoff);
                subagents::reset_views(app);
                subagents::refresh(app);
            }
        }
        // Server-pushed operational warning/error: the startup box, then transcript rows.
        notification::WARNING => {
            if let Some(message) = event
                .params
                .pointer("/warning/message")
                .and_then(Value::as_str)
            {
                match event
                    .params
                    .pointer("/warning/code")
                    .and_then(Value::as_str)
                {
                    Some(notices::HOOK_MESSAGE_CODE) => notices::hook_message(app, message),
                    _ => notices::warn(app, message),
                }
            }
        }
        notification::ERROR => {
            if let Some(message) = event.params["error"]["message"].as_str() {
                notices::error(app, message);
            }
        }
        // ADR 0009: `turn/retrying` is a compatibility notification. New reducers
        // ignore it and derive the retry label from `PublicSessionState.retrying`
        // via `sync_retrying_label` on `session/snapshot`.
        notification::TURN_RETRYING => {}
        notification::SESSION_SIDE_QUESTION_DELTA => {
            crate::side_question::stream(app, &event.params)
        }
        // The handshake reads the runtime itself once the session is attached.
        notification::RUNTIME_UPDATED if !app.session.status.is_started() => {}
        // Narration cancels only on a narrator config change; a plain runtime
        // refresh (after resume, turn/completed, ...) does not.
        notification::RUNTIME_UPDATED => {
            crate::resync::runtime_changed(app);
            apply_runtime_value(app, &event.params);
            notices::show_updated_config_warnings(app, &event.params);
        }
        // `/mcp login` streams the OAuth URL: show it and open the browser.
        notification::MCP_AUTH_URL => {
            let Some(url) = event.params["url"].as_str() else {
                return true;
            };
            // The OAuth bottom-app owns the URL of the login it started; only
            // `/mcp login` prints it and opens the browser itself.
            if app.mcp_oauth.open {
                crate::mcp_oauth::on_auth_url(app, url);
                return true;
            }
            local::add_command_warning(
                &mut app.view.transcript,
                &submission::new_message_id(),
                &format!("Open this URL in your browser:\n\n  {url}"),
            );
            crate::external_url::open(url);
        }
        // The catalog publishes it alongside the canonical one; swallowing it
        // keeps the URL from being handled twice.
        notification::MCP_AUTH_URL_LEGACY => {}
        _ => {}
    }
    true
}

fn entry_finishes_reasoning(entry: &EntryHead) -> bool {
    match entry.entry_type() {
        Some("message") => entry.role.as_deref() == Some("assistant"),
        Some("effect" | "callback") => true,
        Some("checkpoint") => entry.kind.as_deref() == Some("compaction"),
        _ => false,
    }
}

/// A turn ended, live or as read after a resync: its failure row and `/retry` offer, the provider
/// key prompt for a turn refused for its key, and the queued `/compact` it drops.
pub fn settle_turn_end(app: &mut App, client: &Arc<Client>, turn: &PublicTurn) {
    use std::io::IsTerminal;
    let is_terminal = std::io::stdin().is_terminal() && std::io::stdout().is_terminal();
    settle_turn_end_with_tty(app, client, turn, is_terminal);
}

/// Testable entry point for `settle_turn_end` with an explicit TTY flag.
pub fn settle_turn_end_with_tty(
    app: &mut App,
    client: &Arc<Client>,
    turn: &PublicTurn,
    is_terminal: bool,
) {
    settle_retry(app, turn);
    if !crate::oidc_recovery::maybe_open_from_turn_with_tty(app, turn, is_terminal)
        && !app.oidc_recovery.open
        && turn.error_code() == Some("invalid_api_key")
    {
        crate::provider_key::ask_for_active_model(app);
    }
    settle_queued_compact(app, client, turn);
}

/// A turn that failed or was interrupted drops the queued `/compact`, with a notice, unless Enter
/// or Tab kept it through that interrupt. Esc already dropped it silently; another client or an
/// approval timeout did not.
fn settle_queued_compact(app: &mut App, client: &Arc<Client>, turn: &PublicTurn) {
    if crate::commands::compact_queue::requeue(app) {
        return;
    }
    let dropped = match turn.status() {
        Some("failed") => "the turn failed",
        Some("interrupted") => "the turn was interrupted",
        _ => return,
    };
    crate::commands::compact_queue::drop_queued(app, client, Some(dropped));
}

/// A turn ended: mount its failure row, then offer `/retry` for a retryable failure or an
/// interrupt (as the marker Esc left says), or drop the offer. A turn whose prompt is taken back
/// is rewound instead.
fn settle_retry(app: &mut App, turn: &PublicTurn) {
    let retryable = is_retryable(turn);
    let error_row = turn_error_message(app, turn, retryable).map(|(message, hint)| {
        app.terminal_notifier.set_error_message(&message);
        let id = new_message_id();
        local::add_command_error(&mut app.view.transcript, &id, &format!("{message}{hint}"));
        id
    });
    if app.session.taking_back {
        retry::cancel(app);
    } else if retryable || turn.status() == Some("interrupted") {
        retry::offer(app, turn.id.as_deref(), error_row.filter(|_| retryable));
    } else {
        retry::cancel(app);
    }
}

/// Whether `turn` failed with an error `/retry` may get past.
pub fn is_retryable(turn: &PublicTurn) -> bool {
    turn.failure()
        .is_some_and(|code| RETRYABLE_ERROR_CODES.contains(&code))
}

/// Arm `/retry` only on these server-side errors.
const RETRYABLE_ERROR_CODES: &[&str] = &[
    "backend_error",
    "rate_limit",
    "response_too_long",
    "incomplete_stream",
];

/// The error text shown
/// in the transcript on a failed turn. Returns `(message, hint)` where hint
/// is the `/retry` suffix for retryable errors.
fn turn_error_message(app: &App, turn: &PublicTurn, retryable: bool) -> Option<(String, String)> {
    if turn.status() != Some("failed") {
        return None;
    }
    let message = match turn.error_code() {
        Some("rate_limit") => rate_limit_message(app.whoami.account()),
        Some("usage_limit") => crate::usage_limit::message(
            // The account read for the model this turn used, as the footer gauge reads it.
            app.whoami
                .hit(crate::usage_gauge::account_model(app))
                .map_or(&serde_json::Value::Null, |reads| &reads.account),
            turn.error_message(),
            crate::usage_limit::now(),
        ),
        _ => bounded_message(turn.error_message().unwrap_or("Turn failed")).into_owned(),
    };
    let hint = if retryable {
        "\n\nRun /retry [additional instructions] to try again.".to_owned()
    } else {
        String::new()
    };
    Some((message, hint))
}

/// The friendly rate-limit text, with the
/// upgrade line only when the account exposes a rate-limit action.
pub fn rate_limit_message(account: &Value) -> String {
    if account
        .pointer("/rateLimitAction")
        .is_some_and(|action| !action.is_null())
    {
        return "Rate limits exceeded. Please wait a moment before trying again, \
            or upgrade to Pro for higher rate limits and uninterrupted access."
            .to_owned();
    }
    "Rate limits exceeded. Please wait a moment before trying again.".to_owned()
}
