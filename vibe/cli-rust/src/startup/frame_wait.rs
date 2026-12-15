//! A wait the entrypoint runs behind the drawn first frame, before the event loop exists: the
//! shared app server's connect (election, spawn, hello, `initialize`) can take the server's
//! whole boot. The loading animation keeps moving, Ctrl+C or a signal quits, and every other
//! input is held for the loop, which handles it first.

use std::future::Future;

use crossterm::event::{Event, KeyEvent, KeyEventKind};
use tokio::sync::mpsc;

use crate::event_loop::QuitReason;
use crate::server::signal::SignalKind;

/// Inputs held for the loop at most. Past it, the oldest mouse report makes room, so pointer
/// motion never pushes out typed text or a resize. A backlog with no mouse report (keys, pastes,
/// resizes) drops the newest input, a resize included; the next draw still fits the terminal.
pub const MAX_HELD_INPUT: usize = 256;

/// How the wait ended.
pub enum Waited<T> {
    /// The work finished; `held` is what the terminal sent meanwhile, oldest first.
    Done { value: T, held: Vec<Event> },
    /// The user or a signal quit before the work finished; the work was dropped.
    Quit(QuitReason),
}

/// Drive `work` while `repaint` advances one animation frame per pulse tick.
pub async fn behind_first_frame<T>(
    work: impl Future<Output = T>,
    input: &mut mpsc::Receiver<Event>,
    shutdown: impl Future<Output = SignalKind>,
    mut repaint: impl FnMut() -> std::io::Result<()>,
) -> std::io::Result<Waited<T>> {
    tokio::pin!(work, shutdown);
    let mut tick = crate::clock::interval(crate::ui::pulse::TICK_INTERVAL);
    let mut held = Vec::new();
    let mut input_open = true;
    loop {
        tokio::select! {
            biased;
            // A quit wins the race with the work's answer, as in the keyless pre-loop round.
            signal = &mut shutdown => return Ok(Waited::Quit(QuitReason::Signal(signal))),
            event = input.recv(), if input_open => match event {
                Some(Event::Key(key)) if is_quit_key(&key) => {
                    return Ok(Waited::Quit(QuitReason::User));
                }
                Some(event) => hold(&mut held, event),
                // The loop reports a lost terminal; the wait only stops reading.
                None => input_open = false,
            },
            value = &mut work => return Ok(Waited::Done { value, held }),
            _ = tick.tick() => repaint()?,
        }
    }
}

/// Keep `event` for the loop within `MAX_HELD_INPUT`, evicting the oldest mouse report first.
fn hold(held: &mut Vec<Event>, event: Event) {
    if held.len() >= MAX_HELD_INPUT {
        // A dropped event still counts as a replay fence, as the loop's own drains do.
        match held.iter().position(|kept| matches!(kept, Event::Mouse(_))) {
            Some(index) => {
                crate::replay_fence::observe(&held.remove(index));
            }
            None => {
                crate::replay_fence::observe(&event);
                tracing::debug!("input dropped while the app server starts");
                return;
            }
        }
    }
    held.push(event);
}

/// Ctrl+C, the loop's quit key; held keys never reach the composer before it, so it quits at once.
fn is_quit_key(key: &KeyEvent) -> bool {
    key.kind != KeyEventKind::Release && crate::input::is_ctrl_c(key)
}

#[cfg(test)]
mod tests;
