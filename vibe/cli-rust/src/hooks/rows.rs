//! `/hooks` rows: one section per hooks file, headed by where it sits, its hooks under it, filtered by the search.

use super::{kinds, State};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::search_field;
use crate::server::{HookEntry, HookFile};
use crate::utils::paths::collapse_home;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Row {
    /// A file's heading: its index in `hooks.files`.
    File(usize),
    /// A hook: its file and its index in that file.
    Hook(usize, usize),
    /// A disabled line under a heading, such as an empty file.
    Note(usize, &'static str),
    /// Why a file cannot be edited here, or why some of its hooks do not load:
    /// highlighted like a hook, so Enter or `o` opens the file to fix it.
    Problem(usize),
    /// The cwd's own hooks file, ignored while the folder is not trusted.
    Untrusted,
    Blank,
}

impl Row {
    pub fn selectable(&self) -> bool {
        matches!(self, Self::Hook(..) | Self::Problem(_))
    }
}

pub fn rows(state: &State) -> Vec<Row> {
    let query = state.query();
    let mut rows = Vec::new();
    for (file_index, file) in state.hooks.files.iter().enumerate() {
        let hooks: Vec<Row> = file
            .hooks
            .iter()
            .enumerate()
            .filter(|(_, hook)| matches(file, hook, &query))
            .map(|(index, _)| Row::Hook(file_index, index))
            .collect();
        if !query.is_empty() && hooks.is_empty() {
            continue;
        }
        if !rows.is_empty() {
            rows.push(Row::Blank);
        }
        rows.push(Row::File(file_index));
        if file.problem.is_some() {
            rows.push(Row::Problem(file_index));
        }
        if hooks.is_empty() {
            rows.push(Row::Note(file_index, empty_note(file)));
        }
        rows.extend(hooks);
    }
    if rows.is_empty() && !query.is_empty() {
        rows.push(Row::Note(0, "No hooks match this filter"));
    }
    if state.hooks.untrusted_project_file.is_some() && query.is_empty() {
        rows.extend([Row::Blank, Row::Untrusted]);
    }
    rows
}

fn empty_note(file: &HookFile) -> &'static str {
    match (file.exists, file.editable) {
        (_, false) => "No hooks loaded",
        (false, true) => "No file yet: press n to add a hook here",
        (true, true) => "No hooks",
    }
}

fn matches(file: &HookFile, hook: &HookEntry, query: &str) -> bool {
    if query.is_empty() {
        return true;
    }
    let fields = [
        hook.name.as_str(),
        hook.kind.as_str(),
        hook.command.as_str(),
        hook.r#match.as_deref().unwrap_or(""),
        file.plugin.as_deref().unwrap_or(""),
    ];
    fields
        .iter()
        .any(|field| caseless::default_case_fold_str(field).contains(query))
}

/// The highlighted hook and its file.
pub fn highlighted(state: &State) -> Option<(&HookFile, &HookEntry)> {
    let Some(Row::Hook(file, hook)) = rows(state).get(state.list.selected()).cloned() else {
        return None;
    };
    let file = state.hooks.files.get(file)?;
    Some((file, file.hooks.get(hook)?))
}

/// The file of the highlighted row: a hook's, or the one a problem is about.
pub fn highlighted_file(state: &State) -> Option<usize> {
    match rows(state).get(state.list.selected()) {
        Some(Row::Hook(file, _) | Row::Problem(file)) => Some(*file),
        _ => None,
    }
}

/// The file `n` adds to: the highlighted row's when it is editable, else the first editable one.
pub fn target_file(state: &State) -> Option<usize> {
    highlighted_file(state)
        .filter(|file| state.hooks.files[*file].editable)
        .or_else(|| state.hooks.files.iter().position(|file| file.editable))
}

/// Move the highlight onto hook `name` of the file at `path`.
pub fn highlight_hook(app: &mut App, path: &str, name: &str) {
    let state = &app.hooks;
    let found = rows(state).iter().position(|row| match row {
        Row::Hook(file, hook) => {
            let file = &state.hooks.files[*file];
            file.path == path && file.hooks[*hook].name == name
        }
        _ => false,
    });
    if let Some(index) = found {
        app.hooks.list.select(index);
    }
}

/// `Project · ~/repo/.vibe/hooks.toml`; a plugin's reads `User plugin guard · path`.
pub fn heading(file: &HookFile) -> (String, String) {
    let scope = kinds::scope_label(&file.scope);
    let label = match &file.plugin {
        Some(plugin) => format!("{scope} {plugin}"),
        None => scope.to_owned(),
    };
    (label, collapse_home(&file.path))
}

pub fn title(state: &State) -> String {
    let count: usize = state.hooks.files.iter().map(|file| file.hooks.len()).sum();
    format!("Hooks · {count} configured")
}

/// The footer: edit and delete only on a hook of an editable file; open on a hook, and on a problem with Enter too.
pub fn help(state: &State) -> Vec<Hint> {
    let mut list = vec![hints::NAVIGATE];
    if let Some((file, _)) = highlighted(state) {
        if file.editable {
            list.extend([(key::ENTER_E, action::EDIT), ("x", action::DELETE)]);
        }
    }
    match rows(state).get(state.list.selected()) {
        Some(Row::Hook(..)) => list.push(("o", action::OPEN_FILE)),
        Some(Row::Problem(_)) => list.push((key::ENTER_O, action::OPEN_FILE)),
        _ => {}
    }
    if target_file(state).is_some() {
        list.push(("n", action::NEW));
    }
    list.extend([hints::SEARCH, hints::CLOSE]);
    search_field::hints(state.filter.focused, !state.filter.query.is_empty(), &list)
}

/// One details line: what the file says, then what Vibe explains about it, shown dimmed.
pub struct Detail {
    pub label: &'static str,
    pub value: String,
    pub note: String,
}

fn detail(label: &'static str, value: impl Into<String>, note: impl Into<String>) -> Detail {
    Detail {
        label,
        value: value.into(),
        note: note.into(),
    }
}

/// What the details pane says about the highlighted hook.
pub fn details(file: &HookFile, hook: &HookEntry) -> Vec<Detail> {
    let kind = hook.kind.as_str();
    let matched = hook
        .r#match
        .as_deref()
        .filter(|m| !m.is_empty() && *m != "*");
    let mut lines = vec![
        detail("Event", kind, kinds::get(kind).when),
        detail("Command", hook.command.clone(), ""),
        match matched {
            Some(pattern) => detail("Match", pattern, kinds::get(kind).compared_with),
            None => detail(
                "Match",
                "",
                format!("none: runs for {}", kinds::get(kind).without_match),
            ),
        },
        match hook.timeout {
            Some(value) => detail("Timeout", seconds(value), ""),
            None => detail("Timeout", "", "60s, the default"),
        },
    ];
    if hook.strict {
        lines.push(detail("Strict", "yes", "a failure blocks"));
    }
    if let Some(description) = hook.description.as_deref().filter(|d| !d.is_empty()) {
        lines.push(detail("About", description, ""));
    }
    lines.push(detail("File", collapse_home(&file.path), ""));
    lines
}

/// The line an ignored project file gets.
pub fn untrusted(path: &str) -> String {
    let path = collapse_home(path);
    format!("Not loaded: {path}. This folder is not trusted; trust it with /trusted-folders.")
}

pub fn seconds(value: f64) -> String {
    match value.fract() == 0.0 {
        true => format!("{value:.0}s"),
        false => format!("{value}s"),
    }
}
