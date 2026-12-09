//! Transcript search state, view-snapshot lifecycle, and `/find` entry point.

mod extract;
pub mod index;
pub mod jump;
mod keys;
pub mod normalize;
mod snippet;
#[cfg(test)]
mod tests;
mod worker;

use std::sync::Arc;

use ratatui::layout::Rect;

use crate::app::{App, Severity};
use crate::option_list::{MultiAction, OptionList};
use crate::rail::Item;
use crate::search_field::Search;
use crate::selection::RegionId;

pub use index::{Hit, SearchIndex, Source, MIN_QUERY_CHARS};
pub use jump::ScrollRequest;
pub use keys::{handle_key, is_open_key, mouse, paste, step};
pub use worker::{apply_event, sync, Event};

const NOTICE_SECS: u64 = 4;

/// State of the conversation search rail window.
#[derive(Default)]
pub struct TranscriptSearch {
    pub search: Search,
    pub list: OptionList<MultiAction>,
    pub hits: Vec<Hit>,
    pub hits_index: Option<Arc<SearchIndex>>,
    pub list_area: Rect,
    pub pending_scroll: Option<ScrollRequest>,
    pub index: Option<Arc<SearchIndex>>,
    pub snapshot: Option<jump::ViewSnapshot>,
    pub searching: bool,
    pub(crate) generation: u64,
    pub(crate) indexing: bool,
    pub(crate) querying: Option<u64>,
    pub(crate) applied_generation: u64,
    pub(crate) requested_revision: u64,
    pub(crate) requested_query: String,
    pub(crate) requested_raw: bool,
    pub(crate) applied_query: String,
}

/// Whether the search rail window is open.
pub fn is_open(app: &App) -> bool {
    crate::rail::window(app) == Some(Item::Search)
}

/// Whether the search input owns typing keys (keeping ←→ and Tab from the rail).
pub fn typing(app: &App) -> bool {
    is_open(app) && app.transcript_search.search.focused
}

/// The active search query while the window is open and long enough to match.
pub fn active_query(app: &App) -> Option<&str> {
    if !is_open(app) {
        return None;
    }
    let query = app.transcript_search.search.query.as_str();
    index::ready_needle(query).map(|_| query)
}

/// The currently highlighted match while the window is open.
pub fn current_hit(app: &App) -> Option<&Hit> {
    if !is_open(app) {
        return None;
    }
    app.transcript_search
        .hits
        .get(app.transcript_search.list.selected())
}

/// Open the search window, keeping any previous query fully selected so typing replaces it immediately.
pub fn open(app: &mut App) {
    if app.transcript_search.snapshot.is_none() {
        app.transcript_search.snapshot = Some(jump::capture(app));
    }
    app.rail.window = Some(Item::Search);
    let search = &mut app.transcript_search.search;
    search.focused = true;
    search.cursor = search.query.len();
    search.anchor = (!search.query.is_empty()).then_some(0);
    sync(app);
    if !app.transcript_search.searching {
        if let Some(hit) = current_hit(app).cloned() {
            jump::reveal(app, &hit);
        }
    }
}

/// `/find [query]` entry point.
pub fn command(app: &mut App, query: &str) {
    if app.view.transcript.is_empty() || app.subagents.viewed_subagent_id.is_some() {
        crate::ui::notice::show(
            app,
            Severity::Information,
            "Nothing to search in this conversation",
            NOTICE_SECS,
        );
        return;
    }
    open_with_query(app, query);
}

/// `Ctrl+/` entry point from the composer; records baseline analytics when search opens.
pub fn shortcut(app: &mut App) {
    let was_open = is_open(app);
    command(app, "");
    if !was_open && is_open(app) {
        crate::telemetry::slash_command_clicked(app, "/find", "shortcut");
    }
}

/// Open the search window: an empty `query` reuses the previous query selected; a non-empty `query` replaces it.
pub fn open_with_query(app: &mut App, query: &str) {
    crate::completion_manager::dismiss(app);
    app.rail.selected = Some(Item::Search);
    app.rail.chrome = None;
    crate::session_nav::leave(app);
    app.rail.letters = false;
    crate::loops::close(app);
    app.tasks_panel.close_output();
    crate::selection::clear_region(app, RegionId::RailWindow);

    let trimmed = query.trim();
    if trimmed.is_empty() {
        open(app);
        return;
    }
    if app.transcript_search.snapshot.is_none() {
        app.transcript_search.snapshot = Some(jump::capture(app));
    }
    app.rail.window = Some(Item::Search);
    let area = app.transcript_search.search.area;
    let query = trimmed.to_owned();
    let cursor = query.len();
    app.transcript_search.search = Search {
        query,
        cursor,
        anchor: None,
        focused: true,
        area,
    };
    app.transcript_search.list = OptionList::new(0);
    app.transcript_search.hits.clear();
    app.transcript_search.hits_index = None;
    app.transcript_search.requested_query.clear();
    app.transcript_search.applied_query.clear();
    sync(app);
}

/// Accept the current match: keep scroll and unfolding, drop the saved snapshot, and close search.
pub fn confirm(app: &mut App) {
    if let Some(hit) = current_hit(app).cloned() {
        jump::reveal(app, &hit);
    }
    app.transcript_search.snapshot = None;
    let scroll = app.transcript_search.pending_scroll.take();
    close_raw(app);
    app.transcript_search.pending_scroll = scroll;
}

/// Cancel search: restore the pre-search scroll and fold snapshot, then close search.
pub fn cancel(app: &mut App) {
    restore_snapshot(app);
    close_raw(app);
}

/// Restore the pre-search scroll and folds if a snapshot is held (e.g. when switching to another rail window).
pub fn restore_snapshot(app: &mut App) {
    if let Some(snapshot) = app.transcript_search.snapshot.take() {
        jump::restore(app, &snapshot);
    }
}

/// Close the search window without touching the transcript view.
fn close_raw(app: &mut App) {
    if app.rail.window == Some(Item::Search) {
        app.rail.window = None;
    }
    app.transcript_search.search.focused = false;
    app.transcript_search.searching = false;
    app.transcript_search.pending_scroll = None;
    crate::selection::clear_region(app, RegionId::RailWindow);
    crate::rail::leave(app);
}

/// Reset query, cached index and hits when the conversation is cleared or replaced; keeps `generation` monotonic.
pub fn reset(app: &mut App) {
    let area = app.transcript_search.search.area;
    let generation = app.transcript_search.generation.wrapping_add(1);
    app.transcript_search = TranscriptSearch {
        search: Search {
            area,
            ..Search::default()
        },
        generation,
        ..TranscriptSearch::default()
    };
}
