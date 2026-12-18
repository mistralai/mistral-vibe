//! Leaving the page the moment a session is picked: the conversation view
//! shows a loader while the server opens it, and comes back if that fails.

use crate::app::{App, ScrollState};
use crate::transcript::Snapshot;
use crate::ui::loading::OPENING_SESSION_STATUS;

/// A switch in flight: the transcript, with its scroll, to put back when it fails.
pub struct Switching {
    previous: Snapshot,
    scroll: ScrollState,
}

/// Whether the conversation view is waiting on a switch: it takes no prompt meanwhile.
pub fn switching(app: &App) -> bool {
    app.sessions_page.switching.is_some()
}

/// Close the page on an empty conversation with a loader; the request is in flight.
pub(super) fn start(app: &mut App, id: String) {
    crate::rewind::cancel_older(app);
    let previous = app.view.transcript.snapshot();
    let scroll = app.view.scroll_state();
    // The preview read its history: it paints at once, until the opened session's lands.
    match app.sessions_page.preview.snapshot(&id) {
        Some(cached) => {
            app.view.transcript.restore(cached);
            app.view.to_bottom();
        }
        None => app.view.transcript.clear(),
    }
    app.view.transcript_cache.invalidate_layout();
    crate::transcript_search::reset(app);
    app.begin_command_loading(OPENING_SESSION_STATUS);
    app.sessions_page.switching = Some(Switching { previous, scroll });
    app.sessions_page.open = false;
    // The session's own resume reads its history: a settling preview read would fetch it twice.
    super::preview::cancel(app);
}

/// The session opened: the loader goes, the adopted history takes the view.
pub(super) fn landed(app: &mut App) {
    if app.sessions_page.switching.take().is_some() {
        app.view.command_loading = false;
    }
}

/// The switch failed: the previous conversation comes back under the page,
/// which reopens to say why.
pub(super) fn failed(app: &mut App) {
    if abandon(app) {
        app.sessions_page.open = true;
    }
}

/// Put the previous conversation back; false when no switch was in flight.
pub(super) fn abandon(app: &mut App) -> bool {
    let Some(switching) = app.sessions_page.switching.take() else {
        return false;
    };
    app.view.transcript.restore(switching.previous);
    app.view.restore_scroll(switching.scroll);
    app.view.transcript_cache.invalidate_layout();
    crate::transcript_search::reset(app);
    app.view.command_loading = false;
    true
}
