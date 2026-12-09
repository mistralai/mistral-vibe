//! Older session history paged in automatically at the transcript top.

use std::sync::Arc;

use serde_json::{json, Value};

use crate::app::{App, Severity};
use crate::server::{method, Client, HISTORY_LIMIT};
use crate::transcript::HistoryCursor;

/// One `session/history/list` answer for the cursor that asked for it.
pub struct Event {
    cursor: HistoryCursor,
    page: Option<OlderPage>,
}

/// A paged answer; an empty one ends paging.
#[derive(Default)]
pub struct OlderPage {
    pub items: Vec<Value>,
    pub next_cursor: Option<String>,
}

/// Parse a reply; `None` marks it failed, missing `items` included.
pub fn parse_page(page: &Value) -> Option<OlderPage> {
    let items = page.get("items").and_then(Value::as_array)?.clone();
    let next_cursor = page
        .get("nextCursor")
        .and_then(Value::as_str)
        .map(str::to_owned);
    Some(OlderPage { items, next_cursor })
}

/// At most one page request is in flight.
#[derive(Default)]
pub struct OlderHistory {
    loading: bool,
}

/// Whether the shown history has an older page left that the transcript top can load.
fn can_page(app: &App) -> bool {
    // A layout that left out its oldest entries can no longer place older rows.
    app.view.transcript_cache.trimmed() == 0
        && app.subagents.viewed_subagent_id.is_none()
        // A switch paints the preview's copy of a session not resumed yet.
        && !crate::sessions_page::switching(app)
        && app.view.transcript.history_before_cursor().is_some()
}

/// Whether an older page is loading or can still load.
pub fn pending(app: &App) -> bool {
    app.older_history.loading || can_page(app)
}

/// Load the older history page for the shown history, live or a `/resume` preview.
pub fn load_older_history_page(app: &mut App, client: &Arc<Client>) {
    if app.older_history.loading
        || !app.view.at_top
        || app.view.transcript_cache.preparing_history()
        || !can_page(app)
    {
        return;
    }
    let Some(cursor) = app.view.transcript.history_before_cursor().cloned() else {
        return;
    };
    let Some(tx) = app.events.clone() else {
        return;
    };
    app.older_history.loading = true;
    let client = client.clone();
    crate::work::spawn(async move {
        let params = json!({
            "sessionId": cursor.session_id,
            "page": {"cursor": cursor.before, "limit": HISTORY_LIMIT, "direction": "backward"},
        });
        let page = client
            .request(method::SESSION_HISTORY_LIST, params)
            .await
            .inspect_err(|err| tracing::warn!(%err, "older history page failed"))
            .ok()
            .and_then(|page| parse_page(&page));
        crate::input::deliver(Some(tx), Event { cursor, page }).await;
    });
}

/// Prepend the answered page, then let a rewind waiting on it walk back.
pub fn apply_event(app: &mut App, client: &Arc<Client>, event: Event) {
    prepend(app, event);
    crate::rewind::page_landed(app, client);
}

/// Prepend the answered page; a failure ends paging instead of retrying every frame.
fn prepend(app: &mut App, event: Event) {
    app.older_history.loading = false;
    let failed = event.page.is_none();
    let page = event.page.unwrap_or_default();
    let Some(added) =
        app.view
            .transcript
            .prepend_history(&event.cursor, page.items, page.next_cursor)
    else {
        return;
    };
    if failed {
        crate::ui::notice::show(app, Severity::Warning, "Failed to load older messages.", 6);
    }
    if added == 0 {
        return;
    }
    app.view.transcript_cache.start_older_history(added);
    // Selections and a pending toggle anchor point at rows and indices the prepended page shifts.
    app.view.scroll_anchor = None;
    crate::selection::cancel_drag(app);
    app.selection.region = None;
    app.expand_rebuilt_tools();
}
