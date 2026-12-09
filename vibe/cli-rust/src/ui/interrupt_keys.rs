//! The Esc and Ctrl+C labels of the interrupt and narrator stop, read from the steps the key handlers run.

use crate::app::App;
use crate::hints::key;
use crate::input::{ctrl_c, esc};

/// The keys that interrupt the running shell command or turn.
pub fn interrupt(app: &App) -> Option<&'static str> {
    keys_label(esc::step(app).interrupts(), ctrl_c::step(app).interrupts())
}

/// The keys that stop the narrator.
pub fn stop_narrator(app: &App) -> Option<&'static str> {
    keys_label(
        esc::step(app) == esc::Step::StopNarrator,
        ctrl_c::step(app) == ctrl_c::Step::StopNarrator,
    )
}

fn keys_label(esc: bool, ctrl_c: bool) -> Option<&'static str> {
    match (esc, ctrl_c) {
        (true, true) => Some(key::ESC_CTRL_C),
        (true, false) => Some(key::ESC),
        (false, true) => Some(key::CTRL_C),
        (false, false) => None,
    }
}
