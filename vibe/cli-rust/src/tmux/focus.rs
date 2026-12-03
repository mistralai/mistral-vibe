//! Pane focus as terminal focus events, while tmux's `focus-events` is off and tmux forwards none.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use crossterm::event::Event;
use tokio::sync::mpsc;

const POLL_INTERVAL: Duration = Duration::from_secs(1);
const FORMAT: &str = "#{focus-events}\t#{pane_active}\t#{window_active}\t#{session_attached}";

/// Send this pane's focus changes as `FocusGained`/`FocusLost` until the channel closes, none while `paused` (an editor owns the terminal); outside tmux, nothing. The weak sender lets the channel close when the terminal reader stops.
pub fn spawn(weak: mpsc::WeakSender<Event>, paused: Arc<AtomicBool>) {
    if !super::inside() || std::env::var_os("VIBE_REPLAY_FIXTURE").is_some() {
        return;
    }
    let args = super::display_args(FORMAT);
    std::thread::spawn(move || {
        let args: Vec<&str> = args.iter().map(String::as_str).collect();
        // Vibe starts focused, like the notifier.
        let mut reported = Some(true);
        loop {
            std::thread::sleep(POLL_INTERVAL);
            if weak.upgrade().is_none_or(|tx| tx.is_closed()) {
                return;
            }
            let answer = super::run(&args);
            let (now, event) = next(reported, paused.load(Ordering::Relaxed), answer.as_deref());
            let Some(event) = event else {
                reported = now;
                continue;
            };
            // Upgrade only to send: a hung tmux call must not hold the channel open.
            let Some(tx) = weak.upgrade() else {
                return;
            };
            match tx.try_send(event) {
                Ok(()) => reported = now,
                Err(mpsc::error::TrySendError::Closed(_)) => return,
                Err(mpsc::error::TrySendError::Full(_)) => {}
            }
        }
    });
}

/// The focus to remember after a poll answer and the event it calls for; an unknown focus, after a pause, `focus-events on` or a failed poll, is reported again.
pub fn next(
    reported: Option<bool>,
    paused: bool,
    answer: Option<&str>,
) -> (Option<bool>, Option<Event>) {
    let Some(now) = answer.filter(|_| !paused).and_then(pane_focus) else {
        return (None, None);
    };
    let event = match now {
        true => Event::FocusGained,
        false => Event::FocusLost,
    };
    (Some(now), (reported != Some(now)).then_some(event))
}

/// Whether tmux shows the pane, from `FORMAT`'s output; `None` while `focus-events` is on and tmux reports focus itself.
pub fn pane_focus(output: &str) -> Option<bool> {
    let mut fields = output.trim().split('\t');
    if !matches!(fields.next()?, "0" | "off") {
        return None;
    }
    let [pane, window, attached] = [fields.next()?, fields.next()?, fields.next()?];
    Some(pane == "1" && window == "1" && attached != "0")
}
