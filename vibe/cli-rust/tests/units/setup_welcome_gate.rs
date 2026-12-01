//! `--setup`'s welcome gate: the overlapped boot still seeds before any
//! choice — the Enter that would leave the welcome screen is held until
//! the boot lands. The landing itself is inseparable from the async
//! select (verified by the PTY/e2e behavior instead), like the paint hold.

use crossterm::event::KeyCode;

use vibe_rs::setup::wizard::{holds_welcome_enter, OnboardingState, Screen};

use crate::support::key;

fn welcome(done: bool) -> OnboardingState {
    OnboardingState {
        screen: Screen::Welcome,
        welcome_done: done,
        ..OnboardingState::default()
    }
}

#[test]
fn the_welcome_enter_is_held_only_while_the_boot_is_pending() {
    for (case, pending, holds) in [
        ("pending boot holds it", true, true),
        ("landed boot lets it through", false, false),
    ] {
        let held = holds_welcome_enter(pending, &welcome(true), &key(KeyCode::Enter));
        assert_eq!(held, holds, "{case}");
    }
}

#[test]
fn everything_else_stays_live_while_pending() {
    // The typing animation keeps running: an Enter before the text is
    // fully typed is inert with or without the gate.
    assert!(!holds_welcome_enter(
        true,
        &welcome(false),
        &key(KeyCode::Enter)
    ));
    let mut past_welcome = welcome(true);
    past_welcome.screen = Screen::ThemeSelection;
    assert!(!holds_welcome_enter(
        true,
        &past_welcome,
        &key(KeyCode::Enter)
    ));
    // Cancel stays available: Esc is never held.
    assert!(!holds_welcome_enter(
        true,
        &welcome(true),
        &key(KeyCode::Esc)
    ));
}
