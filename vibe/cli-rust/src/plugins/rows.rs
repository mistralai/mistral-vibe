//! `/plugins` option rows: the filtered plugin list plus what failed to load, or one plugin's detail.

use super::text;
use super::State;
use crate::hints::{self, action, key, Hint};
use crate::search_field;
use crate::server::PluginCatalogEntry;

/// One option of the list.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Row {
    /// A selectable plugin, by index into the catalogue.
    Entry(usize),
    /// A selectable installed plugin that is off, by index into the catalogue's `off`.
    Off(usize),
    /// A disabled plain line, such as the empty-list notice.
    Note(&'static str),
    Blank,
    /// The bold `Not loaded` heading above the dropped files.
    Heading(&'static str),
    /// A disabled dim line: a dropped file.
    Dim(String),
    /// A line of a plugin's detail, styled by its role.
    Detail(text::DetailLine),
}

impl Row {
    pub fn selectable(&self) -> bool {
        matches!(self, Self::Entry(_) | Self::Off(_))
    }
}

pub fn rows(state: &State) -> Vec<Row> {
    if let Some(entry) = viewing_entry(state) {
        return text::detail_lines(entry)
            .into_iter()
            .map(Row::Detail)
            .collect();
    }
    let query = state.query();
    let mut rows: Vec<Row> = state
        .catalog
        .plugins
        .iter()
        .enumerate()
        .filter(|(_, entry)| text::matches(&entry.name, &entry.description, &query))
        .map(|(index, _)| Row::Entry(index))
        .collect();
    if rows.is_empty() {
        rows.push(Row::Note(if query.is_empty() {
            "No plugins in this session"
        } else {
            "No plugins match this filter"
        }));
    }
    let off: Vec<Row> = state
        .catalog
        .off
        .iter()
        .enumerate()
        .filter(|(_, plugin)| text::matches(&plugin.name, &plugin.description, &query))
        .map(|(index, _)| Row::Off(index))
        .collect();
    let off_error = state.catalog.off_error.as_ref();
    if !off.is_empty() || off_error.is_some() {
        rows.push(Row::Blank);
        rows.push(Row::Heading("Off"));
        rows.extend(off);
        rows.extend(off_error.map(|error| Row::Dim(format!("Failed to list them: {error}"))));
    }
    if !state.catalog.dropped.is_empty() {
        rows.push(Row::Blank);
        rows.push(Row::Heading("Not loaded"));
        rows.extend(
            state
                .catalog
                .dropped
                .iter()
                .map(|dropped| Row::Dim(text::dropped_line(&dropped.file, &dropped.message))),
        );
    }
    rows
}

/// The plugin a row shows, on or off.
pub fn row_name<'a>(state: &'a State, row: &Row) -> Option<&'a str> {
    match row {
        Row::Entry(index) => Some(&state.catalog.plugins[*index].name),
        Row::Off(index) => Some(&state.catalog.off[*index].name),
        _ => None,
    }
}

/// The highlighted plugin's name.
pub fn selected_name(state: &State) -> Option<String> {
    let row = rows(state).get(state.list.selected())?.clone();
    row_name(state, &row).map(str::to_owned)
}

/// The row of the plugin with this name, whether it is on or off.
pub fn position(state: &State, name: &str) -> Option<usize> {
    rows(state)
        .iter()
        .position(|row| row_name(state, row) == Some(name))
}

/// The plugin whose detail is shown; `None` in the list view or once a reload removed it.
pub fn viewing_entry(state: &State) -> Option<&PluginCatalogEntry> {
    let name = state.viewing.as_deref()?;
    state
        .catalog
        .plugins
        .iter()
        .find(|entry| entry.name == name)
}

pub fn title(state: &State) -> String {
    match viewing_entry(state) {
        Some(entry) => entry.name.clone(),
        None => format!("Plugins · {} in this session", state.catalog.plugins.len()),
    }
}

/// The hint line as `(key, label)` pairs.
pub fn help(state: &State) -> Vec<Hint> {
    if viewing_entry(state).is_some() {
        return vec![("r", action::RELOAD), hints::BACK];
    }
    let filter = &state.filter;
    let mut row = match rows(state).get(state.list.selected()) {
        Some(Row::Entry(_)) => vec![(key::ENTER, action::VIEW)],
        _ => Vec::new(),
    };
    if super::toggle::target(state, true).is_some() {
        row.push(("e", action::ENABLE));
    }
    if super::toggle::target(state, false).is_some() {
        row.push(("d", action::DISABLE));
    }
    let list: Vec<Hint> = [hints::NAVIGATE]
        .into_iter()
        .chain(row)
        .chain([hints::SEARCH, ("r", action::RELOAD), hints::CLOSE])
        .collect();
    search_field::hints(filter.focused, !filter.query.is_empty(), &list)
}
