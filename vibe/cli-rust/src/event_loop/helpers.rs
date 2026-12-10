//! Event-loop handlers and drawing helpers.

use std::sync::Arc;

use crate::app::{App, Status};
use crate::commands::{clear, simple, CommandEvent};
use crate::completion_manager;
use crate::event_handler;
use crate::post_ready::{self, AccountReads};
use crate::server::Client;
use crate::transcript::local;
use anyhow::Result;

pub(super) fn apply_command(app: &mut App, client: &Arc<Client>, command: CommandEvent) -> bool {
    // A `/clear` keeps its loader until its own event settles it.
    if app.session.shell_operation_id.is_none() && !clear::in_flight(app) {
        app.view.command_loading = false;
    }
    let id = format!("rs-command-{}", app.view.transcript.revision());
    match command {
        CommandEvent::LoggedOut(message) => {
            app.exit_message = Some(message);
            return true;
        }
        CommandEvent::Plugins(event) => crate::plugins::apply_event(app, *event),
        CommandEvent::PluginMentions(loaded) => {
            crate::completion_manager::plugin_entries::apply(app, *loaded)
        }
        CommandEvent::TrustedFolders(event) => crate::trusted_folders::apply_event(app, *event),
        CommandEvent::Hooks(event) => crate::hooks::apply_event(app, *event),
        CommandEvent::Skills(event) => crate::skills_browser::apply_event(app, client, *event),
        CommandEvent::Context(event) => {
            let (generation, event) = *event;
            crate::context_app::apply_event(app, generation, event)
        }
        CommandEvent::Result(text) => {
            local::add_command_result(&mut app.view.transcript, &id, &text)
        }
        CommandEvent::Status(text) => {
            local::add_command_status(&mut app.view.transcript, &id, &text)
        }
        CommandEvent::AgentStatistics(text) => {
            crate::commands::provider_auth::add_agent_statistics(app, &id, &text)
        }
        CommandEvent::Renamed(title) => {
            app.terminal_notifier.set_default_title(&title);
            local::add_command_status(
                &mut app.view.transcript,
                &id,
                &format!("Session renamed to \"{title}\"."),
            );
        }
        CommandEvent::Branched {
            old_session_id,
            new_session_id,
            harness,
        } => crate::commands::branch::apply_branched(
            app,
            &old_session_id,
            &new_session_id,
            harness.as_deref(),
        ),
        CommandEvent::Error(text) => local::add_command_error(&mut app.view.transcript, &id, &text),
        CommandEvent::Runtime(runtime, text) => {
            event_handler::apply_runtime_value(app, &runtime);
            local::add_status(&mut app.view.transcript, &id, &text);
        }
        CommandEvent::VoiceSettings {
            runtime,
            previous_enabled,
            enabling_audio,
        } => {
            crate::voice_app::apply_saved(app, &runtime, previous_enabled, enabling_audio);
        }
        CommandEvent::ProxySettings(result) => crate::proxy_setup::apply_read(app, result),
        CommandEvent::PostReady { model, reads } => {
            let plan = reads
                .as_ref()
                .and_then(|reads| post_ready::plan_title(&reads.account));
            let account = reads.as_ref().map(|reads| reads.account.clone());
            cache_reads(app, model, reads);
            crate::startup::banners::sync_plan_offer(app);
            app.view.banner.set_account(plan);
            if let Some(account) = account {
                crate::oidc_migration::maybe_open(app, &account);
            }
        }
        CommandEvent::ArtifactsRead {
            session_id,
            artifacts,
        } => crate::artifacts::apply_list(app, &session_id, artifacts),
        CommandEvent::TaskOutput(page) => crate::tasks_panel::follow::apply(app, client, *page),
        CommandEvent::UntrustedConfig(warning) => {
            if let Some(text) = warning {
                local::add_warning(&mut app.view.transcript, &id, &text);
            }
        }
        CommandEvent::Cleared {
            state,
            previous_session_id,
            seed,
        } => {
            crate::message_queue::abandon_edit_hold(app, client);
            clear::confirmed(app, client, &state, previous_session_id.as_deref());
            if let Some(seed) = seed {
                clear::start_seed_turn(app, client, state.session.id, seed);
            }
        }
        CommandEvent::ClearFailed(text) => {
            let text = match clear::failed(app, client) {
                Some(seed) => format!("{text}\n\nYour prompt was not sent: {seed}"),
                None => text,
            };
            local::add_command_error(&mut app.view.transcript, &id, &text);
        }
        CommandEvent::Compacted {
            session_id,
            state,
            status_id,
        } => {
            crate::commands::compact::apply_manual_compacted(
                app,
                client,
                &session_id,
                *state,
                &status_id,
            );
        }
        CommandEvent::CompactError { status_id, error } => {
            crate::commands::compact::apply_compact_error(app, client, &status_id, &error);
        }
        CommandEvent::RetryStarted => {}
        CommandEvent::RetryFailed { error } => {
            // No turn/completed will arrive; clear the busy state.
            app.set_status(Status::Ready);
            crate::thinking_picker::turn_ended(app);
            app.user_hints
                .on_turn_completed(None, false, crate::user_hints::context(app), false);
            // The interrupted retry never started, so no later turn inherits its interrupt.
            app.queue.interrupt_on_start = None;
            crate::rewind::give_up_take_back(app);
            local::add_command_error(&mut app.view.transcript, &id, &error);
            // The rows the failed attempt left survive; re-offer /retry.
            crate::commands::retry::offer(app, None, Some(id));
            app.terminal_notifier.set_error_message(&error);
            app.terminal_notifier
                .remember_completion(crate::program_status::ProgramState::Error);
        }
        CommandEvent::Whoami { model, reads, auth } => {
            let text = simple::whoami_text(
                reads.as_ref().unwrap_or(&AccountReads::default()),
                auth.as_ref(),
            );
            let reads = reads.map(|mut reads| {
                // Keep a previously cached auth read if this refresh failed.
                if let Some(auth) = auth {
                    reads.auth = Some(auth);
                }
                reads
            });
            cache_reads(app, model, reads);
            local::add_command_result(&mut app.view.transcript, &id, &text);
        }
        CommandEvent::ShellCompleted {
            operation_id,
            error,
        } => {
            crate::program_status::shell_completed_with_error(app, &operation_id, error.as_deref());
            if let Some(error) = error {
                local::add_command_error(&mut app.view.transcript, &id, &error);
            }
        }
    }
    false
}

/// Cache reads under the model they were asked for, which may no longer be the active one.
fn cache_reads(app: &mut App, model: String, reads: Option<AccountReads>) {
    if let Some(reads) = reads {
        app.whoami.store(model, reads);
    }
}

pub(super) fn step_scroll(app: &mut App, replaying: bool) {
    let view = &mut app.view;
    if replaying {
        view.scroll = view.scroll_target;
        return;
    }
    view.scroll = crate::utils::scroll::ease_scroll(view.scroll, view.scroll_target);
}

/// Draw, then the side writes that follow a frame; the frame goes out as one synchronized write.
pub(super) fn draw_synchronized(terminal: &mut crate::terminal::Tui, app: &mut App) -> Result<()> {
    crate::terminal::draw(terminal, app)?;
    crate::pointer::sync(app);
    crate::terminal_notifier::flush(app);
    crate::program_resume::flush(app);
    crate::terminal_cwd::flush(app);
    Ok(())
}

/// One steady-loop frame: sync the file index, advance scroll and history,
/// paint, and kick the older-history page load. Returns whether an animation
/// is still easing (checked after the draw — the draw may set a new glide
/// target for an expansion scrolling into view), whether a history mount is
/// still in flight (both owe another frame).
pub(super) fn redraw_frame(
    app: &mut App,
    client: &Arc<Client>,
    terminal: &mut crate::terminal::Tui,
    replaying: bool,
) -> Result<(bool, bool)> {
    // `/clear`, `/resume`, a rewind or a handoff adopted another session: read its artifacts.
    if matches!(
        app.session.status,
        crate::app::Status::Ready | crate::app::Status::Generating { .. }
    ) {
        crate::artifacts::follow_session(app, client);
        crate::usage_gauge::follow_model(app, client);
    }
    completion_manager::sync_files(app);
    completion_manager::plugin_entries::follow(app, client);
    crate::rail::prune(app);
    // Back on the bare rail from what a letter or a click opened: the cursor returns where it was.
    crate::rail::nav::restore(app);
    let mounting = app
        .view
        .transcript_cache
        .advance_history(&app.view.transcript);
    step_scroll(app, replaying);
    let notice = app.overlays.notice.as_ref().map(|notice| notice.until);
    draw_synchronized(terminal, app)?;
    // A paint-time copy can post its notice after the notice row painted: show it next frame.
    let posted = app
        .overlays
        .notice
        .as_ref()
        .is_some_and(|new| Some(new.until) != notice);
    // The draw may set a new glide target (an expansion scrolling into view), or a navigation mode landing to scroll in.
    let owed = std::mem::take(&mut app.session_nav.owes_frame);
    let animating = app.view.scroll != app.view.scroll_target || posted || owed;
    crate::older_history::load_older_history_page(app, client);
    Ok((animating, mounting))
}

/// Whether the steady frame just drawn is final: no glide, mount or gesture owes another frame.
pub(super) fn frame_settled(app: &App, client: &Client, animating: bool, mounting: bool) -> bool {
    // A request whose replay frames are still on the way: its drain notification wakes the loop.
    !client.owes_replay_frames()
        && app.is_settled()
        && !mounting
        && !animating
        && !crate::selection::is_auto_scrolling(app)
        && !crate::mouse::is_track_paging(app)
}
