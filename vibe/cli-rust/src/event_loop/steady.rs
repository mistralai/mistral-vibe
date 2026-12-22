//! Steady-state event selection.

use anyhow::{Context, Result};

use crate::app::Status;
use crate::{completion_manager, event_handler, turn_summary, ui};

use super::deadlines::{approval_pause_deadline, next_loop_deadline, typing_pause_deadline};
use super::external_editor::open_external_editor;
use super::handoff::TerminalHandoff;
use super::helpers::{apply_command, frame_settled, redraw_frame};
use super::keys::{handle_input_batch, next_input, LoopState};
use super::notifications::{absorb_notification, surface_server_close};
use super::suspend::suspend_once;
use super::{EventLoop, LoopExit, QuitReason, REDRAW_INTERVAL};
use crate::clock;

impl EventLoop {
    pub(super) async fn steady(
        &mut self,
        timings: &mut crate::startup::StartupRecorder,
    ) -> Result<LoopExit> {
        let mut connecting = self.connecting.take();
        let sources = &mut self.sources;
        let input = &mut self.input;
        let shutdown = &mut self.shutdown;
        let replaying = crate::utils::is_replaying();
        // Animations run on UI time; their arms precede the input's, so a tick an advance made due lands before the next fence.
        let mut frame = clock::interval(ui::banner::petit_chat::FRAME_INTERVAL);
        let mut blink = clock::interval(std::time::Duration::from_millis(500));
        let mut spin = clock::interval(ui::pulse::TICK_INTERVAL);
        let mut narrator_anim = clock::interval(ui::narrator::ANIMATION_INTERVAL);
        let mut copy_light = clock::interval(ui::copy_light::FRAME);
        let mut voice_tick = clock::interval_real(std::time::Duration::from_millis(50));
        let mut selection_scroll = clock::interval_real(std::time::Duration::from_millis(50));
        let mut redraw_tick = clock::interval_real(REDRAW_INTERVAL);
        let mut state = LoopState::new();
        state.take_held(&mut self.held_input);
        let mut deferred_notification = None;

        loop {
            if self.app.suspend_requested {
                self.app.suspend_requested = false;
                suspend_once(&mut self.app, &mut self.terminal, &mut self.terminal_guard)
                    .context("resume after suspend")?;
                continue;
            }
            let file = self.app.external_editor_file.take();
            if self.app.external_editor_requested || file.is_some() {
                self.app.external_editor_requested = false;
                let handoff = TerminalHandoff {
                    terminal: &mut self.terminal,
                    guard: &mut self.terminal_guard,
                    reader: &self.input_reader,
                };
                if let Some(signal) = open_external_editor(
                    &mut self.app,
                    &self.client,
                    handoff,
                    sources,
                    shutdown,
                    &mut deferred_notification,
                    file,
                )
                .await
                .context("take the terminal back from the editor")?
                {
                    return Ok(LoopExit::Quit(QuitReason::Signal(signal)));
                }
                state.redraw_pending = true;
                continue;
            }
            // Waiting actions run, oldest first, once what holds each back is done.
            if crate::commands::waiting::flush(&mut self.app, &self.client, &self.config_tx) {
                state.redraw_pending = true;
            }
            if self.app.approval.has_capacity() && crate::question_app::has_capacity(&self.app) {
                if let Some(notification) = deferred_notification.take() {
                    if !event_handler::apply_notification(
                        &mut self.app,
                        &self.client,
                        &notification,
                    ) {
                        deferred_notification = Some(notification);
                    }
                    state.redraw_pending = true;
                }
            }
            tokio::select! {
                biased;
                // First: a signal must land even while other sources are
                // continuously ready, and Ctrl+Z suspension must not leave a
                // Burst backlog of missed animation ticks.
                signal = shutdown.wait() => return Ok(LoopExit::Quit(QuitReason::Signal(signal))),
                result = async { connecting.as_mut().expect("connecting").await }, if connecting.is_some() => {
                    connecting = None;
                    let started = result?;
                    timings.record("child_spawned");
                    self.client = started.client;
                    self.server = Some(started.server);
                    sources.notifications = started.notifications;
                    self.crash_rx = started.crash_rx;
                    self.app.credential_client = Some(self.client.clone());
                    self.app.session.shared_launch = started.shared;
                    if let Some(line) = self.app.session.shared_launch.as_ref().and_then(|s| s.report.fallback_line()) {
                        crate::notices::warn(&mut self.app, &line);
                        state.redraw_pending = true;
                    }
                    crate::setup::boot::start(&mut self.app, &self.client, &self.ready_tx, self.show_unready_config, started.pre_initialized);
                }
                _ = selection_scroll.tick(), if crate::selection::is_auto_scrolling(&self.app)
                    || crate::mouse::is_track_paging(&self.app) =>
                {
                    if crate::selection::is_auto_scrolling(&self.app) {
                        crate::selection::auto_scroll(&mut self.app);
                    }
                    crate::mouse::repeat_track_page(&mut self.app);
                    state.redraw_pending = true;
                }
                // A drawn frame is always behind the loop: the keyed launch
                // painted the unready frame, the replay fold drew its
                // convergence, and every wizard round painted its relaunch
                // before re-entering.
                _ = redraw_tick.tick(), if state.redraw_pending => {
                    let mouse = self.app.session.startup_config.enable_mouse_capture;
                    self.terminal_guard
                        .set_mouse_capture(mouse)
                        .context("set mouse capture")?;
                    let (animating, mounting) = redraw_frame(
                        &mut self.app,
                        &self.client,
                        &mut self.terminal,
                        replaying,
                    )
                    .context("draw the frame")?;
                    if mounting {
                        // Slow draws must leave time for input and newer session replies.
                        redraw_tick.reset();
                    }
                    // Read idle first: tracked work ends only after it queues its result or publishes an index version.
                    crate::replay_fence::ack_if(|| {
                        crate::work::idle()
                            && sources.is_drained(deferred_notification.is_some())
                            && !self.app.completion.files.has_update()
                            && state.deferred_input.is_empty()
                            && frame_settled(&self.app, &self.client, animating, mounting)
                    });
                    state.redraw_pending = animating || mounting;
                    continue;
                }
                // The last tracked task may end without sending anything: re-check the ack.
                _ = crate::work::finished(), if replaying => {
                    state.redraw_pending = true;
                }
                _ = frame.tick() => {
                    if self.app.terminal_notifier.presentation_changed() {
                        crate::terminal_notifier::flush(&mut self.app);
                    }
                    let changed = !self.app.session.startup_config.disable_welcome_banner_animation
                        && self.app.view.banner.tick();
                    state.redraw_pending |= changed;
                }
                _ = spin.tick() => {
                    let subagent_loading = self
                        .app
                        .subagents
                        .viewed_child()
                        .is_some_and(|child| crate::subagents::is_active(child.status));
                    let active = self.app.view.command_loading
                        || crate::sessions_page::loading_shown(&self.app)
                        || crate::operation::compacting(&self.app)
                        || subagent_loading
                        || crate::commands::stress::running(&self.app)
                        || matches!(self.app.session.status, Status::Starting | Status::Generating { .. });
                    if active {
                        self.app.view.pulse_frame = self.app.view.pulse_frame.wrapping_add(1);
                        self.app.view.loading.tick();
                    }
                    let switching = self.app.agents.switching_indicator;
                    if switching {
                        self.app.agents.frame = self.app.agents.frame.wrapping_add(1);
                    }
                    // The index thread has no dedicated source: its version
                    // feed is polled here, so a fresh index repaints an open
                    // `@` popup within one tick.
                    if completion_manager::sync_files(&mut self.app) {
                        state.redraw_pending = true;
                    }
                    state.redraw_pending |= active || switching;
                }
                _ = blink.tick(), if self.app.view.app_focus => {
                    self.app.view.cursor_on = !self.app.view.cursor_on;
                    state.redraw_pending = true;
                }
                _ = voice_tick.tick() => {
                    if self.app.recording_active() {
                        self.app.voice.frame = self.app.voice.frame.wrapping_add(1);
                        state.redraw_pending = true;
                    }
                }
                _ = copy_light.tick(), if self.app.view.copy_light.active() => {
                    self.app.view.copy_light.step();
                    state.redraw_pending = true;
                    redraw_tick.reset_immediately();
                }
                _ = narrator_anim.tick(), if self.app.narrator.state != turn_summary::NarratorState::Idle => {
                    self.app.narrator.frame = self.app.narrator.frame.wrapping_add(1);
                    state.redraw_pending = true;
                }
                Some(ev) = sources.voice.recv() => {
                    self.app.apply_voice_event(ev);
                    state.redraw_pending = true;
                }
                // Draws nothing and settles nothing: analytics never alter the UI.
                // Pre-session events are held until `set_session_id` flushes them.
                Some(event) = sources.telemetry.recv() => {
                    if let Some(session_id) = self.app.session.session_id.clone() {
                        crate::telemetry::send(&self.client, &session_id, event);
                    } else {
                        self.app.session.held_telemetry.push(event);
                    }
                    // Draws nothing, but an emptied channel may be the last thing an ack waits for.
                    state.redraw_pending |= replaying;
                }
                Some(event) = sources.ready.recv() => {
                    // The missing-key verdict is a typed loop exit (the
                    // wizard is a pre-session surface): the loop unwinds and
                    // the entrypoint reruns the
                    // wizard against a fresh child, seeded for the provider
                    // the verdict names.
                    if let crate::startup::StartupEvent::MissingApiKey { provider, env_key } =
                        event
                    {
                        // Input not handled yet was typed at the chat frame: it waits for the
                        // loop that resumes after the wizard instead of answering the wizard.
                        state.hand_back(&mut self.held_input);
                        return Ok(LoopExit::NeedsOnboarding { provider, env_key });
                    }
                    crate::event_handler::apply_startup_event(
                        &mut self.app,
                        &self.client,
                        &self.config_tx,
                        event,
                    );
                    if self.app.trust.open {
                        // Keys typed at the chat frame must not answer a gate
                        // the user has not seen yet; replay fences still count.
                        while let Ok(event) = input.try_recv() {
                            crate::replay_fence::observe(&event);
                        }
                        state.drop_deferred();
                        // The drain may have dropped a resize.
                        let _ = crate::terminal::sync_pixel_reports();
                    }
                    state.redraw_pending = true;
                }
                Some(notification) = sources.notifications.recv(), if deferred_notification.is_none() => {
                    absorb_notification(
                        &mut self.app,
                        &self.client,
                        sources,
                        notification,
                        &mut deferred_notification,
                    );
                    state.redraw_pending = true;
                }
                Some(loaded) = sources.config.recv() => {
                    crate::config::apply_loaded(&mut self.app, loaded);
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until_real(self.app.theme_picker.preview_at) => {
                    crate::theme_picker::preview(&mut self.app);
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until(typing_pause_deadline(&self.app)), if crate::question_app::waiting(&self.app) => {
                    crate::question_app::show_pending(&mut self.app);
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until(approval_pause_deadline(&self.app)), if crate::approval::can_wake(&self.app) => {
                    crate::approval::show_pending(&mut self.app);
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until(self.app.code_preview.show_at) => {
                    crate::code_preview::show(&mut self.app);
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until(next_loop_deadline(&self.app)) => {
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until(self.app.feedback.hide_at) => {
                    crate::feedback::hide_expired(&mut self.app);
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until(self.app.user_hints.working_deadline()) => {
                    self.app.on_working_hint_due();
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until_real(self.app.subagents.refresh_at) => {
                    // One fetch per 50ms window, even while updates stream.
                    crate::subagents::start_refresh(&mut self.app, &self.client);
                    state.redraw_pending = true;
                }
                Some(event) = sources.events.recv() => {
                    crate::ui_event::apply(&mut self.app, &self.client, event);
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until(self.app.sessions_page.preview.at) => {
                    crate::sessions_page::read_preview(&mut self.app, &self.client);
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until(self.app.agents.spinner_at) => {
                    crate::agents::show_switch_spinner(&mut self.app);
                    state.redraw_pending = true;
                }
                _ = clock::sleep_until(self.app.mcp.refresh_at), if self.app.mcp.open => {
                    crate::mcp::background_refresh(&mut self.app, &self.client);
                }
                Some(command) = sources.commands.recv() => {
                    if apply_command(&mut self.app, &self.client, command) {
                        return Ok(LoopExit::Quit(QuitReason::User));
                    }
                    state.redraw_pending = true;
                }
                event = next_input(input, &mut state.deferred_input) => match handle_input_batch(
                    &mut self.app,
                    &self.client,
                    &self.config_tx,
                    input,
                    event,
                    &mut state,
                ) {
                    Err(reason) => return Ok(LoopExit::Quit(reason)),
                    Ok(reset_blink) => {
                        if reset_blink {
                            blink.reset();
                        }
                        let _ = crate::rail::save_use(&mut self.app);
                    }
                },
                changed = self.crash_rx.changed(), if self.server.is_some() && !self.app.server_closed => {
                    if surface_server_close(&mut self.app, changed.is_ok() && *self.crash_rx.borrow()) {
                        state.redraw_pending = true;
                    }
                }
            }
        }
    }
}
