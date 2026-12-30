//! TUI event loop.

use std::sync::Arc;
use std::time::Duration;

use anyhow::{Context, Result};
use tokio::sync::{mpsc, watch};

use crate::app::App;
use crate::commands::CommandEvent;
use crate::config;
use crate::server::signal::SignalKind;
use crate::server::{method, Client, Notification, SESSION_STOP_GRACE};
use crate::session_exit;
use crate::startup::StartupEvent;
use crate::voice::VoiceEvent;

mod arms;
mod deadlines;
mod external_editor;
mod handoff;
mod helpers;
pub(crate) mod keys;
#[doc(hidden)]
pub use keys::{handle_resize, route_key};
pub mod notifications;
mod paste;
pub mod reconnect;
#[doc(hidden)]
pub use paste::route as route_paste;
mod steady;
mod suspend;

const NOTIF_DRAIN_CAP: u32 = 512;
pub(crate) const REDRAW_INTERVAL: Duration = Duration::from_micros(16_667);
/// Bounded command-result channel; slash-command results are sparse, drop on full.
pub const COMMAND_CHANNEL_CAP: usize = 16;
/// Bounded voice-event channel; transcription deltas burst, drop on full.
pub const VOICE_CHANNEL_CAP: usize = 256;
/// Why the interactive event loop exited cleanly.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum QuitReason {
    /// User-initiated quit (`/exit`, Ctrl+C, Ctrl+D, or startup-rejected exit).
    User,
    /// An OS shutdown signal arrived.
    Signal(SignalKind),
    /// The terminal input stream ended (PTY hangup or closed stdin).
    TerminalLost,
}

impl QuitReason {
    /// True when the user asked Vibe to end rather than the terminal or OS terminating it.
    pub fn is_user_initiated(self) -> bool {
        matches!(self, Self::User | Self::Signal(SignalKind::Interrupt))
    }

    /// True when the terminal disappeared or an external termination signal arrived.
    pub fn is_terminal_loss(self) -> bool {
        matches!(
            self,
            Self::TerminalLost | Self::Signal(SignalKind::Terminate | SignalKind::Hangup)
        )
    }
}

/// How the steady loop ended: a plain quit, or the handshake's missing-key
/// verdict — the wizard is a pre-session surface that never runs inside the
/// TUI, so the loop hands its parts back to `main` for the wizard round and
/// its child.
pub enum LoopExit {
    /// The user exited, a signal arrived, or the terminal disconnected.
    Quit(QuitReason),
    /// The server reports a missing API key; the pre-session wizard round
    /// runs, seeded for the provider the verdict names (the server derives
    /// the env var itself at store-credential).
    NeedsOnboarding {
        provider: String,
        env_key: Option<String>,
    },
}

/// `EventLoop::run`'s result: either the run finished (exit sequence done)
/// or the loop unwound for the pre-session wizard.
pub enum RunOutcome {
    /// The run ended: the terminal is restored, the resume block printed,
    /// and the child reaped.
    Finished {
        result: Result<()>,
        summary: Option<session_exit::SessionExitSummary>,
    },
    /// The wizard must run, seeded for the provider the verdict names; the
    /// loop's parts are handed back untouched (the wizard needs the live
    /// terminal and input stream).
    NeedsOnboarding {
        parts: Box<EventLoop>,
        provider: String,
        env_key: Option<String>,
    },
}

/// Owned by the loop so exiting mid-connect also cancels election and fallback.
pub type Connecting = futures::future::RemoteHandle<Result<crate::shared_server::Started>>;

pub struct EventLoop {
    pub terminal: crate::terminal::Tui,
    pub terminal_guard: crate::terminal::TerminalGuard,
    pub app: App,
    pub client: Arc<Client>,
    pub connecting: Option<Connecting>,
    /// The live app-server; the missing-key wizard replaces it with a fresh private child.
    pub server: Option<crate::server::ServerHandle>,
    /// The launch used for the first spawn; reused by that replacement.
    pub launch: crate::server::process::Launch,
    pub config_tx: mpsc::Sender<config::Loaded>,
    pub sources: EventSources,
    pub input: mpsc::Receiver<crossterm::event::Event>,
    /// Pending input carried across the onboarding round.
    pub held_input: Vec<crossterm::event::Event>,
    /// Pauses `input` while the external editor owns the terminal.
    pub input_reader: crate::terminal_events::Reader,
    pub crash_rx: watch::Receiver<bool>,
    pub shutdown: crate::server::signal::ShutdownSignal,
    /// Startup-event sender; the post-wizard handshake re-spawn reuses it.
    pub ready_tx: mpsc::Sender<StartupEvent>,
    /// Whether the first config read had no cache, forwarded to the retried handshake.
    pub show_unready_config: bool,
}

pub struct EventSources {
    pub notifications: mpsc::Receiver<Notification>,
    pub ready: mpsc::Receiver<StartupEvent>,
    pub config: mpsc::Receiver<config::Loaded>,
    pub events: mpsc::Receiver<crate::ui_event::UiEvent>,
    pub commands: mpsc::Receiver<CommandEvent>,
    pub voice: mpsc::Receiver<VoiceEvent>,
    pub telemetry: mpsc::Receiver<crate::telemetry::TelemetryEvent>,
}

impl EventSources {
    /// Whether every queued event has been applied (the file index feed is checked beside it).
    /// A deferred notification parks the stream on the user, so it is not waited for.
    fn is_drained(&self, notifications_parked: bool) -> bool {
        (notifications_parked || self.notifications.is_empty())
            && self.ready.is_empty()
            && self.config.is_empty()
            && self.events.is_empty()
            && self.commands.is_empty()
            && self.voice.is_empty()
            && self.telemetry.is_empty()
    }
}

impl EventLoop {
    /// Fold what the pre-TUI worktree wait buffered (the gate's handshake),
    /// so the first frame is the state the event loop would have converged
    /// to: the settle rides the `Ready` event's absorbed notifications,
    /// moving the footer cwd before the terminal paints the project path.
    /// A missing-key verdict is the same exit as the live one: the rest of
    /// the stale buffer is dropped, not re-driven — the fresh child the
    /// wizard round spawns runs its own handshake.
    pub fn replay_startup(
        &mut self,
        startup: Vec<StartupEvent>,
        timings: &mut crate::startup::StartupRecorder,
    ) -> Result<Option<LoopExit>> {
        self.follow_width();
        for event in startup {
            if let StartupEvent::MissingApiKey { provider, env_key } = event {
                return Ok(Some(LoopExit::NeedsOnboarding { provider, env_key }));
            }
            crate::event_handler::apply_startup_event(
                &mut self.app,
                &self.client,
                &self.config_tx,
                event,
            );
        }
        crate::terminal::draw(&mut self.terminal, &mut self.app).context("draw the first frame")?;
        crate::program_resume::flush(&mut self.app);
        crate::terminal_cwd::flush(&mut self.app);
        timings.record("first_draw");
        crate::startup::mark_first_draw();
        crate::event_handler::flush_startup_telemetry(&mut self.app);
        Ok(None)
    }

    /// The layouts that depend on the terminal width learn it before the first frame; resizes follow.
    fn follow_width(&mut self) {
        if let Ok(size) = self.terminal.size() {
            crate::sessions_page::folders::resized(&mut self.app, size.width);
        }
    }

    /// Run to an exit; the summary is read only on a clean exit, the only case
    /// that prints the resume block.
    pub async fn run(mut self, timings: &mut crate::startup::StartupRecorder) -> RunOutcome {
        self.follow_width();
        let (result, quit_reason) = match self.steady(timings).await {
            Ok(LoopExit::Quit(reason)) => (Ok(()), Some(reason)),
            Ok(LoopExit::NeedsOnboarding { provider, env_key }) => {
                return RunOutcome::NeedsOnboarding {
                    parts: Box::new(self),
                    provider,
                    env_key,
                };
            }
            Err(error) => (Err(error), None),
        };
        crate::turn_summary::cancel(&mut self.app);
        crate::oidc_migration::cancel_for_exit(&mut self.app, &self.client);
        let _paused = release_terminal(
            &mut self.app,
            &mut self.input,
            &self.input_reader,
            self.terminal_guard,
            self.terminal,
            quit_reason,
        )
        .await;
        crate::oidc_migration::await_exit(&mut self.app, &self.client, &mut self.shutdown).await;
        // Read the exit summary while the server is still alive, before the
        // session/stop drain; only a clean exit prints the resume block.
        let summary = match &result {
            Ok(()) => Some(session_exit::exit_summary(&self.app, &self.client).await),
            Err(_) => None,
        };
        // The resume block prints right after the TUI comes down, before the
        // worktree cleanup.
        if result.is_ok() {
            session_exit::print_session_resume_message(summary.as_ref());
            session_exit::print_exit_message(self.app.exit_message.as_deref());
        }
        // Worktree exit cleanup runs while the server still serves requests:
        // session/stop is its exit signal, and the remove questions must be
        // answered before it. The server discounts this session's own worktree
        // holder, so a clean created worktree removes without a prompt.
        if result.is_ok() {
            crate::worktree_exit::cleanup_on_exit(&self.app, &self.client, &mut self.shutdown)
                .await;
        }
        // Send session/stop so the app-server drains and exits cleanly; bounded
        // by one grace period or a later signal so we never hang on it.
        if let Some(sid) = self.app.session.session_id.clone() {
            let stop = stop_session(&self.client, &sid, &mut self.sources.telemetry);
            tokio::select! {
                _ = stop => {}
                _ = crate::clock::sleep_real(SESSION_STOP_GRACE) => {}
                _ = self.shutdown.wait() => {}
            }
        }
        // EOF is a private server's exit signal; without it the reader task's
        // writer clone keeps the pipe open and wait_with_grace always SIGKILLs.
        self.client.close_stdin().await;
        // Graceful child shutdown: session/stop was sent above, wait then reap.
        // TerminalGuard was dropped before the server wait, so the terminal is
        // already restored. The server's own exit code after a stop is not
        // reportable: its close() cancels the readline serve task, so it always
        // exits non-zero even on a clean stop.
        if let Some(server) = self.server.take() {
            server.finish("exit").await;
        }
        crate::observability::memory::log_exit_rss();
        RunOutcome::Finished { result, summary }
    }
}

/// Give the terminal back on a quit: input closed and the reader paused before the restore, so
/// no report in flight (a mouse move) is echoed into the shell. Keep the returned pause until the
/// process stops reading the terminal: dropping it resumes the reader.
pub async fn release_terminal(
    app: &mut App,
    input: &mut mpsc::Receiver<crossterm::event::Event>,
    input_reader: &crate::terminal_events::Reader,
    terminal_guard: crate::terminal::TerminalGuard,
    terminal: crate::terminal::Tui,
    quit_reason: Option<QuitReason>,
) -> crate::terminal_events::Paused {
    // Closing input cancels the stream without joining an OS reader thread.
    input.close();
    let paused = input_reader.pause().await;
    if let Some(reason) = quit_reason {
        crate::program_resume::shutdown(app, reason);
    }
    crate::terminal_notifier::shutdown(&mut app.terminal_notifier);
    crate::terminal_cwd::shutdown(app);
    terminal_guard.finish(&paused);
    crate::terminal::release(terminal);
    paused
}

/// Flush queued telemetry, then `session/stop`, so exit-time events such as
/// `/exit` reach the server before it drains.
pub async fn stop_session(
    client: &Client,
    session_id: &str,
    telemetry: &mut mpsc::Receiver<crate::telemetry::TelemetryEvent>,
) {
    crate::telemetry::flush(client, session_id, telemetry).await;
    // The session was on screen until now: nothing in it is unread.
    let seen = serde_json::json!({ "sessionId": session_id });
    let _ = client.request(method::SESSION_MARK_AS_SEEN, seen).await;
    let params = serde_json::json!({"sessionId": session_id, "reason": null});
    let _ = client.request(method::SESSION_STOP, params).await;
}
