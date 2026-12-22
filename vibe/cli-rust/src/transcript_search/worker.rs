//! Background indexing and query execution for transcript search, with generation-based stale dropping.

use std::sync::Arc;

use crate::app::App;
use crate::option_list::OptionList;

use super::{current_hit, index, is_open, jump, Hit, SearchIndex};

/// Background indexing/search result delivered through `UiEvent`.
pub struct Event {
    pub(super) was_build: bool,
    pub(super) generation: u64,
    pub(super) index: Arc<SearchIndex>,
    pub(super) query: String,
    pub(super) hits: Vec<Hit>,
}

/// The transcript revision the index answers for, and the account's plan: a goal
/// billing stopped is titled by the plan (`usage_limit::goal_stop_title`), so a
/// plan change rebuilds the index too.
pub(super) fn index_revision(app: &App) -> u64 {
    let vibe_plan = crate::usage_gauge::vibe_key(app);
    crate::usage_limit::set_vibe_plan(vibe_plan);
    app.view.transcript.revision() << 1 | u64::from(vibe_plan)
}

/// Ensure the background index and hits match the current transcript, query, and `/raw` mode.
pub fn sync(app: &mut App) {
    let revision = index_revision(app);
    let raw = app.view.raw;
    let query = app.transcript_search.search.query.clone();
    let index_fresh = app
        .transcript_search
        .index
        .as_ref()
        .is_some_and(|idx| idx.revision == revision && idx.raw == raw);
    let same_request = app.transcript_search.requested_revision == revision
        && app.transcript_search.requested_query == query
        && app.transcript_search.requested_raw == raw;

    let needle = index::ready_needle(&query);
    if same_request && (needle.is_none() || index_fresh || app.transcript_search.indexing) {
        return;
    }

    let had_results = !app.transcript_search.hits.is_empty()
        || !app.transcript_search.applied_query.is_empty()
        || app.transcript_search.searching;
    app.transcript_search.requested_revision = revision;
    app.transcript_search.requested_query = query.clone();
    app.transcript_search.requested_raw = raw;
    app.transcript_search.generation = app.transcript_search.generation.wrapping_add(1);
    let generation = app.transcript_search.generation;

    if needle.is_none() {
        app.transcript_search.hits.clear();
        app.transcript_search.hits_index = None;
        app.transcript_search.list = OptionList::new(0);
        app.transcript_search.searching = false;
        app.transcript_search.querying = None;
        app.transcript_search.applied_query.clear();
        if had_results {
            if let Some(snapshot) = app.transcript_search.snapshot.clone() {
                jump::restore(app, &snapshot);
            }
        }
        // Pre-warm once on open when no cached index exists yet, without churning during live streaming.
        if app.transcript_search.index.is_none() && !app.transcript_search.indexing {
            spawn_build_and_query(app, revision, raw, generation, String::new(), None);
        }
        return;
    }

    let needle = needle.unwrap_or_default();
    if index_fresh {
        let Some(index) = app.transcript_search.index.clone() else {
            return;
        };
        dispatch_query(app, index, generation, query, needle);
        return;
    }
    if app.transcript_search.indexing {
        // One build is already in flight; `apply_event` will re-check revision and query when it lands.
        app.transcript_search.searching = true;
        return;
    }
    spawn_build_and_query(app, revision, raw, generation, query, Some(needle));
}

/// Apply a finished background index/query result on the main thread.
pub fn apply_event(app: &mut App, event: Event) {
    if event.was_build {
        app.transcript_search.indexing = false;
    }
    if app.transcript_search.querying == Some(event.generation) {
        app.transcript_search.querying = None;
    }
    let revision = index_revision(app);
    let raw = app.view.raw;
    let index_matches = event.index.revision == revision && event.index.raw == raw;
    if index_matches {
        app.transcript_search.index = Some(Arc::clone(&event.index));
    }
    if !is_open(app) {
        app.transcript_search.searching = false;
        return;
    }
    if !index_matches {
        if !app.transcript_search.indexing {
            let query = app.transcript_search.search.query.clone();
            if let Some(needle) = index::ready_needle(&query) {
                let generation = app.transcript_search.generation;
                spawn_build_and_query(app, revision, raw, generation, query, Some(needle));
            }
        }
        return;
    }
    if event.generation != app.transcript_search.generation {
        // Only a freshly finished index build needs to kick off a queued query for `current`.
        let current = app.transcript_search.generation;
        if event.was_build
            && app.transcript_search.querying != Some(current)
            && app.transcript_search.applied_generation != current
        {
            let query = app.transcript_search.search.query.clone();
            if let Some(needle) = index::ready_needle(&query) {
                dispatch_query(app, event.index, current, query, needle);
            }
        }
        return;
    }
    app.transcript_search.searching = false;
    app.transcript_search.applied_generation = event.generation;
    if index::ready_needle(&event.query).is_none() {
        return;
    }
    let previous = app
        .transcript_search
        .hits
        .get(app.transcript_search.list.selected())
        .map(|hit| (Arc::clone(&hit.entry_id), hit.occurrence));
    let query_changed = app.transcript_search.applied_query != event.query;
    let last = event.hits.len().saturating_sub(1);
    let selected = if query_changed {
        last
    } else {
        previous
            .as_ref()
            .and_then(|(id, occ)| {
                event
                    .hits
                    .iter()
                    .position(|hit| &hit.entry_id == id && hit.occurrence == *occ)
            })
            .unwrap_or(last)
            .min(last)
    };
    app.transcript_search.hits = event.hits;
    app.transcript_search.hits_index = Some(Arc::clone(&event.index));
    app.transcript_search.applied_query = event.query;
    app.transcript_search.list.select(selected);
    let after = current_hit(app).map(|hit| (Arc::clone(&hit.entry_id), hit.occurrence));
    if query_changed || previous != after {
        if let Some(hit) = current_hit(app).cloned() {
            jump::reveal(app, &hit);
        } else if let Some(snapshot) = app.transcript_search.snapshot.clone() {
            jump::restore(app, &snapshot);
        }
    }
}

fn dispatch_query(
    app: &mut App,
    index: Arc<SearchIndex>,
    generation: u64,
    query: String,
    needle: String,
) {
    if tokio::runtime::Handle::try_current().is_err() {
        let hits = index.query(&needle);
        apply_event(
            app,
            Event {
                was_build: false,
                generation,
                index,
                query,
                hits,
            },
        );
        return;
    }
    app.transcript_search.searching = true;
    app.transcript_search.querying = Some(generation);
    crate::ui_event::spawn(app, async move {
        let hits = crate::work::spawn_blocking({
            let index = Arc::clone(&index);
            move || index.query(&needle)
        })
        .await
        .unwrap_or_default();
        Event {
            was_build: false,
            generation,
            index,
            query,
            hits,
        }
    });
}

fn spawn_build_and_query(
    app: &mut App,
    revision: u64,
    raw: bool,
    generation: u64,
    query: String,
    needle: Option<String>,
) {
    let raw_entries = index::snapshot(&app.view.transcript, raw);
    if tokio::runtime::Handle::try_current().is_err() {
        let index = Arc::new(SearchIndex::build(raw_entries, revision, raw));
        let hits = needle
            .as_deref()
            .map(|n| index.query(n))
            .unwrap_or_default();
        apply_event(
            app,
            Event {
                was_build: true,
                generation,
                index,
                query,
                hits,
            },
        );
        return;
    }
    app.transcript_search.indexing = true;
    app.transcript_search.searching = needle.is_some();
    if needle.is_some() {
        app.transcript_search.querying = Some(generation);
    }
    crate::ui_event::spawn(app, async move {
        let (index, hits) = crate::work::spawn_blocking(move || {
            let index = Arc::new(SearchIndex::build(raw_entries, revision, raw));
            let hits = needle
                .as_deref()
                .map(|n| index.query(n))
                .unwrap_or_default();
            (index, hits)
        })
        .await
        .unwrap_or_else(|_| {
            (
                Arc::new(SearchIndex::build(Vec::new(), revision, raw)),
                Vec::new(),
            )
        });
        Event {
            was_build: true,
            generation,
            index,
            query,
            hits,
        }
    });
}
