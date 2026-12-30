//! Bodies of the steady loop's select arms that need only the app, the client and the input.

use std::sync::Arc;

use crossterm::event::Event;
use tokio::sync::mpsc;

use crate::app::{App, Status};
use crate::server::{Client, Notification};
use crate::startup::StartupEvent;
use crate::{completion_manager, config, event_handler};

use super::keys::LoopState;
use super::LoopExit;

/// Apply the notification held back for a full approval or question queue once either has room;
/// whether to redraw.
pub(super) fn retry_deferred(
    app: &mut App,
    client: &Arc<Client>,
    deferred: &mut Option<Notification>,
) -> bool {
    if !app.approval.has_capacity() || !crate::question_app::has_capacity(app) {
        return false;
    }
    let Some(notification) = deferred.take() else {
        return false;
    };
    if !event_handler::apply_notification(app, client, &notification) {
        *deferred = Some(notification);
    }
    true
}

/// One banner frame; whether to redraw.
pub(super) fn frame_tick(app: &mut App) -> bool {
    if app.terminal_notifier.presentation_changed() {
        crate::terminal_notifier::flush(app);
    }
    !app.session.startup_config.disable_welcome_banner_animation && app.view.banner.tick()
}

/// One spinner tick; whether to redraw.
pub(super) fn spin_tick(app: &mut App) -> bool {
    let subagent_loading = app
        .subagents
        .viewed_child()
        .is_some_and(|child| crate::subagents::is_active(child.status));
    let active = app.view.command_loading
        || crate::sessions_page::loading_shown(app)
        || crate::operation::compacting(app)
        || subagent_loading
        || crate::commands::stress::running(app)
        || matches!(
            app.session.status,
            Status::Starting | Status::Generating { .. }
        );
    if active {
        app.view.pulse_frame = app.view.pulse_frame.wrapping_add(1);
        app.view.loading.tick();
    }
    let switching = app.agents.switching_indicator;
    if switching {
        app.agents.frame = app.agents.frame.wrapping_add(1);
    }
    // The index thread has no dedicated source: its version
    // feed is polled here, so a fresh index repaints an open
    // `@` popup within one tick.
    let synced = completion_manager::sync_files(app);
    synced || active || switching
}

/// Send one analytics event, or hold it until the session has an id.
pub(super) fn route_telemetry(
    app: &mut App,
    client: &Arc<Client>,
    event: crate::telemetry::TelemetryEvent,
) {
    if let Some(session_id) = app.session.session_id.clone() {
        crate::telemetry::send(client, &session_id, event);
    } else {
        app.session.held_telemetry.push(event);
    }
}

/// Apply one startup event; `Some` exits the loop for the onboarding wizard.
pub(super) fn on_ready(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
    input: &mut mpsc::Receiver<Event>,
    state: &mut LoopState,
    held_input: &mut Vec<Event>,
    event: StartupEvent,
) -> Option<LoopExit> {
    // The missing-key verdict is a typed loop exit (the
    // wizard is a pre-session surface): the loop unwinds and
    // the entrypoint reruns the
    // wizard against a fresh child, seeded for the provider
    // the verdict names.
    if let StartupEvent::MissingApiKey { provider, env_key } = event {
        // Input not handled yet was typed at the chat frame: it waits for the
        // loop that resumes after the wizard instead of answering the wizard.
        state.hand_back(held_input);
        return Some(LoopExit::NeedsOnboarding { provider, env_key });
    }
    event_handler::apply_startup_event(app, client, config_tx, event);
    if app.trust.open {
        // Keys typed at the chat frame must not answer a gate
        // the user has not seen yet; replay fences still count.
        while let Ok(event) = input.try_recv() {
            crate::replay_fence::observe(&event);
        }
        state.drop_deferred();
        // The drain may have dropped a resize.
        let _ = crate::terminal::sync_pixel_reports();
    }
    None
}
