//! Navigation mode over the main conversation: a cursor on one item, newest first, and the item's actions.

use std::sync::Arc;

use crate::app::{App, Severity};
use crate::server::{Client, HistoryEntry};

pub mod items;
mod keys;
pub mod text;

pub use items::{Item, Kind};
pub use keys::{handle_key, hints};

/// The cursor, and the items the last frame laid out.
#[derive(Default)]
pub struct SessionNav {
    /// The item key the cursor is on; `None` while navigation mode is elsewhere.
    pub cursor: Option<String>,
    /// The last frame's items, oldest first; listed only while the cursor is on the conversation.
    pub items: Vec<Item>,
    /// The next frame that draws the conversation scrolls the cursor's item into view; it stays set across frames that draw none, so it owes no frame.
    pub reveal: bool,
    /// A landing asked for that scroll during a draw: the event loop owes one more frame, once.
    pub owes_frame: bool,
    /// A group Right opened: the next frame moves the cursor onto its first member.
    pub entering: Option<String>,
    /// Whether `c` copies the cursor's item, for its key at a transcript revision: the hint reads it every frame.
    pub copyable: Option<(String, u64, bool)>,
}

/// Whether `c` copies `item`: the cached answer when it is fresh, else worked out.
pub fn copyable(app: &App, item: &Item) -> bool {
    let transcript = &app.view.transcript;
    let fresh = |(key, revision, _): &&(String, u64, bool)| {
        *key == item.key && *revision == transcript.revision()
    };
    match app.session_nav.copyable.as_ref().filter(fresh) {
        Some(&(_, _, copyable)) => copyable,
        None => text::copyable(transcript, item),
    }
}

/// Cache whether `c` copies the cursor's item, once per item and transcript revision.
fn cache_copyable(app: &mut App) {
    let Some(item) = current(app).cloned() else {
        app.session_nav.copyable = None;
        return;
    };
    let revision = app.view.transcript.revision();
    let fresh = app.session_nav.copyable.as_ref();
    if fresh.is_some_and(|(key, at, _)| *key == item.key && *at == revision) {
        return;
    }
    let copyable = text::copyable(&app.view.transcript, &item);
    app.session_nav.copyable = Some((item.key, revision, copyable));
}

/// Whether the cursor is on the conversation.
pub fn active(app: &App) -> bool {
    app.rail.focused && app.session_nav.cursor.is_some()
}

/// The cursor's key resolved against `items`: a group Right entered lands on its first member, and a key that left lands on the nearest item.
pub fn resolve(items: &[Item], cursor: &str, entering: Option<&str>) -> Option<usize> {
    let member = entering.and_then(|group| {
        items
            .iter()
            .position(|item| item.parent.as_deref() == Some(group))
    });
    member
        .or_else(|| items.iter().position(|item| item.key == cursor))
        // A key gone from the list sits in a group that now folds it, the innermost listed one.
        .or_else(|| {
            items
                .iter()
                .rposition(|item| item.hides.iter().any(|id| id == cursor))
        })
        .or_else(|| items.len().checked_sub(1))
}

/// After a frame listed `items`: the cursor settles on the item `resolve` gives.
pub fn update(nav: &mut SessionNav, items: Vec<Item>) {
    let entering = nav.entering.take();
    if let Some(cursor) = nav.cursor.as_deref() {
        let at = resolve(&items, cursor, entering.as_deref());
        nav.cursor = at.map(|at| items[at].key.clone()).or(nav.cursor.take());
    }
    nav.items = items;
}

/// The item under the cursor.
pub fn current(app: &App) -> Option<&Item> {
    let items = &app.session_nav.items;
    let at = resolve(items, app.session_nav.cursor.as_deref()?, None)?;
    items.get(at)
}

/// Put the cursor on `key` and scroll it into view.
pub fn focus(app: &mut App, key: String) {
    app.session_nav.entering = None;
    app.session_nav.cursor = Some(key);
    app.session_nav.reveal = true;
    app.rail.chrome = None;
}

/// The key a cursor entering the conversation takes: no item has it, so the next frame lands it on the newest item it shows, without scrolling while one shows.
pub const NEWEST: &str = "";

/// Whether Ctrl+X can land on the conversation: the main one shows an entry.
pub fn reachable(app: &App) -> bool {
    app.subagents.viewed_subagent_id.is_none() && !app.view.transcript.is_empty()
}

/// Land on the newest item on screen, which the next frame resolves.
pub fn enter(app: &mut App) {
    focus(app, NEWEST.to_owned());
}

/// After a frame listed the main conversation: with no item to walk, the cursor goes on to the chips and the input box, else the mode ends.
pub fn settled(app: &mut App) {
    let listed = app.rail.focused && app.subagents.viewed_subagent_id.is_none();
    if listed {
        cache_copyable(app);
    }
    if !listed || app.session_nav.cursor.is_none() || !app.session_nav.items.is_empty() {
        return;
    }
    leave(app);
    crate::rail::nav::below_conversation(app);
    if app.rail.chrome.is_none() && crate::rail::selected(app).is_none() {
        crate::rail::leave(app);
    }
}

/// The cursor leaves the conversation, and frames stop listing its items.
pub fn leave(app: &mut App) {
    app.session_nav.entering = None;
    app.session_nav.cursor = None;
    app.session_nav.items.clear();
}

fn copy(app: &mut App, text: Option<String>) {
    match text {
        Some(text) => crate::ui::notice::copied(app, &text),
        None => crate::ui::notice::show(app, Severity::Information, "Nothing to copy", 4),
    }
}

/// `c`: the item's text as shown.
pub fn copy_shown(app: &mut App) {
    let Some(item) = current(app).cloned() else {
        return;
    };
    let text = text::shown(&app.view.transcript, &item);
    copy(app, text);
}

/// `m`: an agent message's Markdown source.
pub fn copy_source(app: &mut App) {
    let Some(item) = current(app).cloned() else {
        return;
    };
    let text = text::source(&app.view.transcript, &item);
    copy(app, text);
}

/// `r`: rewind to the user message under the cursor, as `/rewind` would.
pub fn rewind(app: &mut App, client: &Arc<Client>) {
    if let Some(item) = current(app).filter(|item| item.kind == Kind::User).cloned() {
        crate::rewind::select_entry(app, client, &item.key);
    }
}

/// Whether `item` is the interrupt marker offering `/retry`.
pub fn retryable(app: &App, item: &Item) -> bool {
    let entry = app.view.transcript.entry_by_id(&item.entry);
    matches!(entry.map(|entry| entry.entry), Some(HistoryEntry::Interrupt(marker)) if marker.retryable)
}

/// Resume the interrupted turn as `/retry` would, back in the input box.
fn retry(app: &mut App, client: &Arc<Client>) {
    crate::rail::leave(app);
    crate::telemetry::slash_command_clicked(app, "/retry", "navigation");
    crate::commands::retry::start_retry(app, client, "");
}

/// The child session Enter opens on a subagent call, when the subagent list can show it.
pub fn child_session(app: &App, item: &Item) -> Option<String> {
    if item.kind != Kind::Subagent || !app.subagents.status_list_enabled {
        return None;
    }
    let raw = app.view.transcript.entry_raw(&item.key)?;
    let child = raw.pointer("/detail/childSessionId")?.as_str()?;
    // Only a child the list still shows has a view to open.
    let listed = app
        .subagents
        .sessions
        .iter()
        .any(|session| session.id == child);
    listed.then(|| child.to_owned())
}

/// Enter: retry an interrupt offering `/retry`, type in a `/btw` thread from its row or box, open a subagent's own view, else fold or unfold the item.
pub fn activate(app: &mut App, client: &Arc<Client>) {
    let Some(item) = current(app).cloned() else {
        return;
    };
    if retryable(app, &item) {
        return retry(app, client);
    }
    let side = crate::side_question::input_thread(&item.entry)
        .or_else(|| crate::side_question::row_thread(&item.entry));
    if let Some(thread) = side {
        return crate::side_question::focus_input(app, thread);
    }
    match child_session(app, &item) {
        Some(child) => crate::subagents::show_subagent_chat(app, &child),
        None => toggle(app, &item.key),
    }
}

/// Fold `key` open or shut, or every paste of the prompt it names, keeping the cursor's item in view.
pub fn toggle(app: &mut App, key: &str) {
    let (transcript, expanded) = (&app.view.transcript, &mut app.view.expanded);
    let toggled = transcript
        .toggle_fold(expanded, key)
        .or_else(|| transcript.toggle_pastes(expanded, key));
    app.view.transcript_cache.invalidate_layout();
    app.session_nav.reveal |= toggled.is_some();
    // A second arrow before the next frame reads the fold it just made, not the last frame's.
    let item = app
        .session_nav
        .items
        .iter_mut()
        .find(|item| item.key == key);
    if let (Some(item), Some(opened)) = (item, toggled) {
        item.open = opened;
    }
}
