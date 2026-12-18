//! Entering and leaving navigation mode: Ctrl+X lands on the conversation, a chip or the input box.

use super::{nav, open_item, painted, used, window_open};
use crate::app::App;

/// Enter navigation mode with the rail's letters, on the conversation's newest item, else the open window's chip, the first chip or the composer's model.
pub fn enter(app: &mut App) -> bool {
    let first = painted(app).first().copied();
    let window = open_item(app).is_some();
    // Ctrl+X inside the mode only shows the letters again, the cursor staying where it is.
    let reentering = app.rail.focused;
    let conversation = !window && !reentering && crate::session_nav::reachable(app);
    // An open window keeps the keyboard: the composer and footer targets only take it on the bare rail.
    let chrome = (first.is_none() && !conversation && !window)
        .then(|| nav::first(app))
        .flatten();
    if first.is_none() && chrome.is_none() && !conversation {
        return false;
    }
    crate::completion_manager::dismiss(app);
    crate::selection::blur_composer(app);
    // The /btw box gives the keyboard back too; Enter on it in the mode takes it again.
    crate::side_question::blur(app);
    // One telemetry entry per stay in the mode.
    if !reentering {
        let landed_on = match (conversation, chrome) {
            (true, _) => "conversation",
            (false, None) => "rail",
            (false, Some(_)) => "input_box",
        };
        crate::telemetry::navigation_mode_started(app, landed_on);
    }
    app.rail.letters = first.is_some();
    used::mark_used(app);
    if reentering {
        return true;
    }
    let open = open_item(app);
    app.rail.focused = true;
    app.rail.selected = open.or(first);
    app.rail.chrome = chrome;
    if conversation {
        crate::session_nav::enter(app);
    }
    true
}

/// Navigation mode set over an approval or a question: Esc and Ctrl+C come back to it.
pub fn over_answer(app: &App) -> bool {
    app.focus() == crate::focus::Focus::Rail && (app.approval.open || app.question_app.open)
}

/// A picker navigation mode opened over the approval or question it set aside; the loop list, which `leave_box` hands to the rail, is not one.
pub fn picker_over_answer(app: &App) -> bool {
    app.rail.above_answer
        && (app.approval.open || app.question_app.open)
        && app.picker_focused()
        && app.focus() != crate::focus::Focus::Loops
}

/// Hand the keyboard back to the prompt; the jump letters go with the focus.
pub fn leave(app: &mut App) {
    app.rail.focused = false;
    app.rail.letters = false;
    app.rail.chrome = None;
    app.rail.back = None;
    crate::session_nav::leave(app);
}

/// Leave the letters: back to the open window, which still closes to the rail, else to the prompt.
pub fn back(app: &mut App) {
    match window_open(app) {
        true => app.rail.letters = false,
        false => leave(app),
    }
}
