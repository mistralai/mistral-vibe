//! View snapshot (for Esc cancel), temporary single-match unfolding, and jump scroll requests.

use std::collections::HashSet;

use crate::app::{App, Status};

use super::Hit;

/// Scroll request resolved on the next transcript frame once the unfolded entry has been laid out.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ScrollRequest {
    pub entry_index: usize,
    pub occurrence: usize,
    pub query: String,
}

/// Transcript scroll and fold state saved when opening search, restored on Esc cancel.
#[derive(Clone)]
pub struct ViewSnapshot {
    scroll: u16,
    scroll_target: u16,
    top_pin: Option<u16>,
    expanded: HashSet<String>,
}

/// Snapshot the transcript's current scroll position and expanded folds.
pub fn capture(app: &App) -> ViewSnapshot {
    ViewSnapshot {
        scroll: app.view.scroll,
        scroll_target: app.view.scroll_target,
        top_pin: app.view.top_pin,
        expanded: app.view.expanded.clone(),
    }
}

/// Restore a previously captured view snapshot and cancel any pending search jump.
pub fn restore(app: &mut App, snapshot: &ViewSnapshot) {
    app.view.scroll = snapshot.scroll;
    app.view.scroll_target = snapshot.scroll_target;
    app.view.top_pin = snapshot.top_pin;
    if app.view.expanded != snapshot.expanded {
        app.view.expanded = snapshot.expanded.clone();
        app.view.transcript_cache.invalidate_layout();
    }
    app.transcript_search.pending_scroll = None;
}

/// Temporarily unfold only the containers enclosing `hit` (restoring prior folds from the snapshot) and schedule a scroll.
pub fn reveal(app: &mut App, hit: &Hit) {
    let before = app.view.expanded.clone();
    if let Some(snapshot) = app.transcript_search.snapshot.as_ref() {
        app.view.expanded = snapshot.expanded.clone();
    }
    let running = matches!(
        app.session.status,
        Status::Starting | Status::Generating { .. }
    );
    let transcript = &app.view.transcript;
    let prompt_index = (0..=hit.entry_index)
        .rev()
        .find(|&idx| !transcript.turn_details(idx, running).is_empty());
    if let Some(prompt_idx) = prompt_index {
        for group in transcript.turn_details(prompt_idx, running) {
            if (group.first..=group.last).contains(&hit.entry_index) {
                app.view.expanded.insert(group.key);
            }
        }
    }
    if let Some(entry) = transcript.entry(hit.entry_index) {
        if let Some(group) = entry.group {
            app.view.expanded.insert(group.key);
        }
        if hit.in_body {
            if crate::transcript::grouping::opens_unfolded(entry.entry) {
                app.view.expanded.remove(hit.entry_id.as_ref());
            } else {
                app.view.expanded.insert(hit.entry_id.to_string());
            }
        }
    }
    if app.view.expanded != before {
        app.view.transcript_cache.invalidate_layout();
    }
    app.view.top_pin = None;
    app.transcript_search.pending_scroll = Some(ScrollRequest {
        entry_index: hit.entry_index,
        occurrence: hit.occurrence,
        query: app.transcript_search.search.query.clone(),
    });
}
