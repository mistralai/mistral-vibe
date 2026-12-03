//! With tmux's `focus-events` off, the pane counts as focused when tmux shows it to an attached client.

use crossterm::event::Event;
use vibe_rs::tmux::focus::{next, pane_focus};

const SHOWN: Option<&str> = Some("0\t1\t1\t1");
const HIDDEN: Option<&str> = Some("0\t0\t1\t1");

#[test]
fn only_a_change_from_the_reported_focus_sends_an_event() {
    assert_eq!(next(Some(true), false, SHOWN), (Some(true), None));
    assert_eq!(
        next(Some(true), false, HIDDEN),
        (Some(false), Some(Event::FocusLost))
    );
    assert_eq!(next(Some(false), false, HIDDEN), (Some(false), None));
    assert_eq!(
        next(Some(false), false, SHOWN),
        (Some(true), Some(Event::FocusGained))
    );
}

#[test]
fn focus_events_on_or_a_failed_poll_forgets_the_focus_so_the_next_answer_is_reported() {
    for answer in [Some("1\t0\t1\t1"), None, Some("")] {
        assert_eq!(next(Some(false), false, answer), (None, None), "{answer:?}");
    }
    assert_eq!(
        next(None, false, SHOWN),
        (Some(true), Some(Event::FocusGained))
    );
    assert_eq!(
        next(None, false, HIDDEN),
        (Some(false), Some(Event::FocusLost))
    );
}

#[test]
fn a_paused_reader_gets_no_event_then_the_focus_again_on_resume() {
    assert_eq!(next(Some(true), true, HIDDEN), (None, None));
    assert_eq!(next(None, true, SHOWN), (None, None));
    assert_eq!(
        next(None, false, SHOWN),
        (Some(true), Some(Event::FocusGained)),
        "an unchanged focus is still reported after the pause"
    );
}

#[test]
fn the_active_pane_of_the_active_window_in_an_attached_session_is_focused() {
    assert_eq!(pane_focus("0\t1\t1\t1\n"), Some(true));
    assert_eq!(pane_focus("off\t1\t1\t2"), Some(true));
}

#[test]
fn another_pane_window_or_a_detached_session_is_not() {
    assert_eq!(pane_focus("0\t0\t1\t1"), Some(false));
    assert_eq!(pane_focus("0\t1\t0\t1"), Some(false));
    assert_eq!(pane_focus("0\t1\t1\t0"), Some(false));
}

#[test]
fn focus_events_on_or_an_unreadable_answer_leaves_focus_to_the_terminal() {
    assert_eq!(pane_focus("1\t0\t1\t1"), None);
    assert_eq!(pane_focus("on\t0\t1\t1"), None);
    assert_eq!(pane_focus("0\t1"), None);
    assert_eq!(pane_focus(""), None);
}
