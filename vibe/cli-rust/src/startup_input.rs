//! Drop the input a picker-first startup gets before its picker is on screen.

use std::time::Duration;

use crossterm::event::{Event, KeyCode, KeyModifiers, MouseEventKind};

use crate::app::{App, Status};
use crate::cli::StartupInput;

/// Keys typed while the picker appears must not act on it unseen.
const GRACE_PERIOD: Duration = Duration::from_secs(1);

/// When the startup picker, opened now, starts taking input.
pub fn accepts_at() -> crate::clock::UiInstant {
    crate::clock::now()
        + crate::utils::timeout_or_env("VIBE_TEST_RESUME_PICKER_GRACE_MS", GRACE_PERIOD)
}

/// Whether typed input reaches no surface right now; the composer hides its caret meanwhile.
pub fn ignores_input(app: &App) -> bool {
    // The trust gate is on screen and has its own grace period.
    if app.session.startup_input != StartupInput::Ignored || app.trust.open {
        return false;
    }
    match app.sessions_page.accepts_at {
        Some(at) => app.sessions_page.open && crate::clock::now() < at,
        None => matches!(app.session.status, Status::Starting),
    }
}

/// Whether `event` is dropped: typed input while `ignores_input` holds.
pub fn drops(app: &App, event: &Event) -> bool {
    is_typed(event) && ignores_input(app)
}

/// Keys, pastes and clicks; Ctrl+C always goes through.
fn is_typed(event: &Event) -> bool {
    match event {
        Event::Key(key) => {
            !(key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('c'))
        }
        Event::Mouse(mouse) => matches!(
            mouse.kind,
            MouseEventKind::Down(_) | MouseEventKind::Up(_) | MouseEventKind::Drag(_)
        ),
        Event::Paste(_) => true,
        _ => false,
    }
}
