//! Ctrl+G: hand the terminal to the external editor, then load what it saved; `/skills` opens a skill's file in it as it is.

use std::ffi::OsString;
use std::path::PathBuf;
use std::sync::Arc;

use anyhow::Result;

use crate::app::{App, Severity};
use crate::external_editor;
use crate::server::signal::{ShutdownSignal, SignalKind};
use crate::server::{Client, Notification};
use crate::ui_event::UiEvent;

use super::handoff::{Lent, TerminalHandoff};
use super::notifications::absorb_notification;
use super::EventSources;

const EDITOR_EXIT_GRACE: std::time::Duration = std::time::Duration::from_millis(500);

enum Outcome {
    Saved,
    Cancelled,
    Failed(std::io::Error),
}

/// Edit the composer text, or `file` as it is, in the external editor; returns the shutdown signal if one ended the run.
pub(super) async fn open_external_editor(
    app: &mut App,
    client: &Arc<Client>,
    handoff: TerminalHandoff<'_>,
    sources: &mut EventSources,
    shutdown: &mut ShutdownSignal,
    deferred: &mut Option<Notification>,
    file: Option<PathBuf>,
) -> Result<Option<SignalKind>> {
    let editor =
        external_editor::get_editor(std::env::var("VISUAL").ok(), std::env::var("EDITOR").ok());
    if let Some(file) = file {
        let argv = external_editor::command(&editor, &file);
        let lent = handoff.begin().await;
        let (outcome, later) =
            match wait_for_editor(&argv, app, client, sources, shutdown, deferred).await {
                Ok(edited) => edited,
                Err(signal) => {
                    lent.abandon();
                    return Ok(Some(signal));
                }
            };
        if let Outcome::Failed(error) = outcome {
            show_error(app, format!("Could not open editor {editor}: {error}"));
        }
        crate::skills_browser::reread(app, client);
        crate::hooks::reread(app, client);
        return finish(app, client, lent, later);
    }
    let initial = app.chat_input.submitted_text();
    let file = match draft_file(&initial) {
        Ok(file) => file,
        Err(error) => {
            show_error(app, format!("Could not create the file to edit: {error}"));
            return Ok(None);
        }
    };
    let argv = external_editor::command(&editor, &file);
    let lent = handoff.begin().await;
    let (outcome, later) =
        match wait_for_editor(&argv, app, client, sources, shutdown, deferred).await {
            Ok(edited) => edited,
            Err(signal) => {
                lent.abandon();
                return Ok(Some(signal));
            }
        };
    // The saved text lands before the terminal is taken back, so a terminal error cannot drop it.
    match outcome {
        Outcome::Saved => match std::fs::read(&file) {
            Ok(bytes) => {
                let saved = String::from_utf8_lossy(&bytes);
                if let Some(text) = external_editor::edited_text(&initial, &saved) {
                    external_editor::apply(app, text);
                }
            }
            Err(error) => show_error(app, format!("Could not read the edited text: {error}")),
        },
        Outcome::Failed(error) => {
            show_error(app, format!("Could not open editor {editor}: {error}"));
        }
        Outcome::Cancelled => {}
    }
    finish(app, client, lent, later)
}

/// Take the terminal back from the editor, then land the answers that waited for it to close.
fn finish(
    app: &mut App,
    client: &Arc<Client>,
    lent: Lent<'_>,
    later: Vec<UiEvent>,
) -> Result<Option<SignalKind>> {
    let ended = lent.end();
    for event in later {
        crate::ui_event::apply(app, client, event);
    }
    ended?;
    crate::tmux_hint::refresh(app);
    app.terminal_notifier.invalidate_title();
    app.terminal_notifier.invalidate_program_status();
    app.program_resume.invalidate();
    Ok(None)
}

/// A closed `vibe_*.md` temp file holding the draft, removed on drop.
fn draft_file(initial: &str) -> std::io::Result<tempfile::TempPath> {
    let mut file = tempfile::Builder::new()
        .prefix("vibe_")
        .suffix(".md")
        .tempfile()?;
    std::io::Write::write_all(&mut file, initial.as_bytes())?;
    Ok(file.into_temp_path())
}

/// Run the editor to completion while the agent's notifications keep flowing, with the answers
/// that wait for it to close; `Err(signal)` on shutdown, which drops them.
async fn wait_for_editor(
    argv: &[OsString],
    app: &mut App,
    client: &Arc<Client>,
    sources: &mut EventSources,
    shutdown: &mut ShutdownSignal,
    deferred: &mut Option<Notification>,
) -> std::result::Result<(Outcome, Vec<UiEvent>), SignalKind> {
    let Some((program, args)) = argv.split_first() else {
        return Ok((Outcome::Cancelled, Vec::new()));
    };
    let mut cmd = tokio::process::Command::new(program);
    cmd.args(args).kill_on_drop(true);
    crate::child_env::strip_tokio_command(&mut cmd);
    let mut child = match cmd.spawn() {
        Ok(child) => child,
        Err(error) => return Ok((Outcome::Failed(error), Vec::new())),
    };
    // Answers that wait for the editor to close, in order.
    let mut later = Vec::new();
    loop {
        tokio::select! {
            biased;
            signal = shutdown.wait_ignoring_interrupt() => {
                stop(&mut child).await;
                return Err(signal);
            }
            // A non-zero exit (Vim's `:cq`) abandons the edit.
            status = child.wait() => {
                let outcome = match status {
                    Ok(status) if status.success() => Outcome::Saved,
                    _ => Outcome::Cancelled,
                };
                return Ok((outcome, later));
            }
            // A `connection/resync` read keeps session events aside until it lands: land it now,
            // ahead of the notifications, which a burst could keep ready all along. The answers
            // that came before it land first, so none overwrites the state the read caught up.
            Some(event) = sources.events.recv() => match event {
                UiEvent::Resync(event) => {
                    for event in later.drain(..) {
                        crate::ui_event::apply(app, client, event);
                    }
                    crate::resync::apply_event(app, client, event);
                }
                event => later.push(event),
            },
            // Undrained notifications would overflow the reader's backlog during a long edit.
            Some(notification) = sources.notifications.recv(), if deferred.is_none() => {
                absorb_notification(app, client, sources, notification, deferred);
            }
        }
    }
}

/// Ask the editor to quit so it restores the terminal and drops its swap file, then force it.
async fn stop(child: &mut tokio::process::Child) {
    #[cfg(unix)]
    if let Some(pid) = child.id().and_then(|pid| libc::pid_t::try_from(pid).ok()) {
        unsafe { libc::kill(pid, libc::SIGTERM) };
    }
    if tokio::time::timeout(EDITOR_EXIT_GRACE, child.wait())
        .await
        .is_err()
    {
        let _ = child.kill().await;
    }
}

fn show_error(app: &mut App, message: String) {
    crate::notices::inline(app, Severity::Error, &message);
}
