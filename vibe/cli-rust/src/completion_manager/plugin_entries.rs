//! `@` plugin entries: the plugins on for the session, read once an `@` popup opened, and their atomic insertion.

use std::sync::Arc;

use super::{CompletionEntry, Origin};
use crate::app::App;
use crate::input_modes::InputMode;
use crate::server::{Client, PluginCatalogEntry};
use crate::utils::fuzzy;

/// Bound on offered plugins; a session pinning more offers the first ones.
pub const MAX_PLUGINS: usize = 256;

/// One plugin the session runs, as the `@` popup offers it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Plugin {
    /// Identity name: what the chip inserts and its marker names.
    pub name: String,
    pub display_name: String,
    pub description: String,
}

impl From<PluginCatalogEntry> for Plugin {
    fn from(entry: PluginCatalogEntry) -> Self {
        let display_name = entry
            .display_name
            .map(|display| display.trim().to_owned())
            .filter(|display| !display.is_empty())
            .unwrap_or_else(|| entry.name.clone());
        Self {
            name: entry.name,
            display_name,
            description: entry.description,
        }
    }
}

/// Which session, at which `/reload-plugins` count, a read is for.
pub type ReadKey = (String, u64);

/// The session's plugins as the `@` popup knows them.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub enum ReadState {
    #[default]
    Unread,
    Reading(ReadKey),
    Read(ReadKey, Vec<Plugin>),
}

/// The `@` popup's plugins: read only once an `@` popup opened.
#[derive(Default)]
pub struct Offered {
    pub wanted: bool,
    pub state: ReadState,
}

/// A finished read, handed back to the main thread; `None` when it failed.
pub struct Loaded {
    pub key: ReadKey,
    pub plugins: Option<Vec<Plugin>>,
}

fn current_key(app: &App) -> Option<ReadKey> {
    let session = app.session.session_id.clone()?;
    Some((session, app.plugins.reloads))
}

/// The plugins read for the current session and reload, if any.
fn current(app: &App) -> &[Plugin] {
    match &app.completion.plugins.state {
        ReadState::Read(key, plugins) if Some(key) == current_key(app).as_ref() => plugins,
        _ => &[],
    }
}

/// Read the plugins once an `@` popup wants them and the last read is for another session or reload.
pub fn follow(app: &mut App, client: &Arc<Client>) {
    let Some(key) = current_key(app).filter(|_| app.completion.plugins.wanted) else {
        return;
    };
    let fresh = match &app.completion.plugins.state {
        ReadState::Reading(read) | ReadState::Read(read, _) => *read == key,
        ReadState::Unread => false,
    };
    if fresh {
        return;
    }
    app.completion.plugins.state = ReadState::Reading(key.clone());
    // The open popup drops the rows of the session or reload read before.
    refresh_keeping_highlight(app);
    crate::commands::spawn_session(app, client, move |client, session_id| async move {
        let read = crate::plugins::mentionable(&client, &session_id).await;
        let plugins = read
            .map(|plugins| {
                let reachable = plugins.into_iter().take(MAX_PLUGINS);
                reachable.map(Plugin::from).collect()
            })
            .map_err(|error| tracing::warn!(%error, "plugin read for @ mentions failed"))
            .ok();
        crate::commands::CommandEvent::PluginMentions(Box::new(Loaded { key, plugins }))
    });
}

/// Store a read unless a newer one started since. A failed read leaves the
/// plugins unread and the popup without plugin rows, so the next `@`
/// keystroke reads them again; no retry runs while the popup idles.
pub fn apply(app: &mut App, loaded: Loaded) {
    let offered = &mut app.completion.plugins;
    if offered.state != ReadState::Reading(loaded.key.clone()) {
        return;
    }
    let Some(plugins) = loaded.plugins else {
        offered.state = ReadState::Unread;
        refresh_keeping_highlight(app);
        app.completion.plugins.wanted = false;
        return;
    };
    offered.state = ReadState::Read(loaded.key, plugins);
    refresh_keeping_highlight(app);
}

/// Plugins matching the `@` query in `start..end`, best score first: only a
/// bare word standing alone after whitespace names a plugin, never in a shell command.
pub(super) fn entries(app: &App, start: usize, end: usize) -> Vec<CompletionEntry> {
    let input = &app.chat_input.input;
    let query = &input[start + 1..end];
    let alone = input[..start]
        .chars()
        .next_back()
        .is_none_or(char::is_whitespace);
    let shell = app.chat_input.mode == InputMode::Bash;
    if !alone || shell || query.contains(['/', '\\', '"', '\'', '~']) {
        return Vec::new();
    }
    let mut scored: Vec<(i64, CompletionEntry)> = current(app)
        .iter()
        .filter_map(|plugin| {
            let score =
                fuzzy::score(query, &plugin.name).max(fuzzy::score(query, &plugin.display_name))?;
            Some((score, entry(plugin)))
        })
        .collect();
    scored.sort_by_key(|(score, _)| std::cmp::Reverse(*score));
    scored.into_iter().map(|(_, entry)| entry).collect()
}

/// The display name, when it says more than the name, leads the description.
fn entry(plugin: &Plugin) -> CompletionEntry {
    let description = match (
        plugin.display_name == plugin.name,
        plugin.description.is_empty(),
    ) {
        (true, _) => plugin.description.clone(),
        (false, true) => plugin.display_name.clone(),
        (false, false) => format!("{} · {}", plugin.display_name, plugin.description),
    };
    CompletionEntry {
        label: format!("@{}", plugin.name),
        description,
        origin: Some(Origin::Plugin),
    }
}

/// Replace `start..end` with the `@name` chip, followed by a space.
pub(super) fn insert(app: &mut App, label: &str, start: usize, end: usize) {
    let name = label.strip_prefix('@').unwrap_or(label);
    let text = format!("{label} ");
    app.chat_input.input.replace_range(start..end, &text);
    app.chat_input.cursor = start + text.len();
    app.chat_input.sync_mentions_at(start);
    let chip_end = start + label.len();
    app.chat_input
        .add_plugin_mention(start, chip_end, Arc::from(name));
}

/// `refresh` after the plugin rows changed under an open popup: the
/// highlighted row (same label and origin) stays highlighted while it is
/// still listed, so a plugin read landing never moves the highlight.
fn refresh_keeping_highlight(app: &mut App) {
    let highlighted = app
        .completion
        .entries
        .get(app.completion.selected)
        .map(|entry| (entry.label.clone(), entry.origin));
    super::refresh(app);
    let Some((label, origin)) = highlighted else {
        return;
    };
    let entries = &app.completion.entries;
    if let Some(at) = entries
        .iter()
        .position(|entry| entry.label == label && entry.origin == origin)
    {
        if at != app.completion.selected {
            app.completion.selected = at;
            app.completion.reveal = true;
        }
    }
}

#[cfg(test)]
mod tests;
