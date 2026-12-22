//! `/hooks`: the hooks a session here runs, grouped by the file that declares them, to add, edit or delete.

pub mod confirm;
pub mod form;
mod keys;
pub mod kinds;
pub mod rows;
mod save;

use std::sync::Arc;

use ratatui::layout::Rect;
use serde_json::{json, Value};

use crate::app::App;
use crate::commands::submission::new_message_id;
use crate::option_list::{MultiAction, OptionList};
use crate::search_field::Search;
use crate::server::request_error::describe;
use crate::server::{method, Client, HooksList};
use crate::transcript::local;
pub use confirm::Confirm;
pub use form::Form;
pub use keys::{handle_key, mouse, paste};
use rows::Row;

/// Lines one wheel notch scrolls the list.
const WHEEL_STEP: usize = 2;
/// Every saved change ends with this, since hooks bind when a session starts.
pub const APPLIES: &str = "It applies to new sessions: run /clear to start one.";

#[derive(Default)]
pub struct State {
    /// While set the browser replaces the input box.
    pub open: bool,
    pub hooks: HooksList,
    pub filter: Search,
    /// Enter, `e`, `x` and `o` act on the highlight, so a click highlights first.
    pub list: OptionList<MultiAction>,
    pub list_area: Rect,
    /// The highlighted hook's details pane, scrolled on its own.
    pub details: crate::pane_scroll::PaneScroll,
    /// The add or edit form, in place of the list while open.
    pub form: Option<Form>,
    /// A deletion waiting to be confirmed, in place of the list.
    pub confirm: Option<Confirm>,
    /// A save or delete in flight; further ones wait for its answer.
    pub saving: bool,
    /// The last request's failure, shown above the footer until the next action.
    pub error: Option<String>,
}

impl State {
    pub fn query(&self) -> String {
        caseless::default_case_fold_str(self.filter.query.trim())
    }
}

/// What a saved change did, for its notice and telemetry.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Change {
    Created,
    Edited,
    Deleted,
}

impl Change {
    fn verb(self) -> &'static str {
        match self {
            Self::Created => "Added",
            Self::Edited => "Saved",
            Self::Deleted => "Deleted",
        }
    }

    pub(crate) fn action(self) -> &'static str {
        match self {
            Self::Created => "create",
            Self::Edited => "edit",
            Self::Deleted => "delete",
        }
    }
}

pub enum Event {
    /// `/hooks` read the files: open the browser on them.
    Read(Result<HooksList, String>),
    /// The files read again after the external editor; dropped once the browser closed.
    Reread(Result<HooksList, String>),
    Changed {
        change: Change,
        name: String,
        path: String,
        scope: String,
        kind: String,
        answer: Result<HooksList, String>,
    },
}

/// `/hooks`: read the session's hooks files, then open the browser on them.
pub fn show(app: &mut App, client: &Arc<Client>) {
    let params = json!({ "cwd": app.session.cwd });
    request(app, client, method::HOOKS_LIST, params, Event::Read);
}

/// Reread the files after the external editor closed on one, keeping the highlight.
pub fn reread(app: &mut App, client: &Arc<Client>) {
    if app.hooks.open {
        let params = json!({ "cwd": app.session.cwd });
        request(app, client, method::HOOKS_LIST, params, Event::Reread);
    }
}

pub fn apply_event(app: &mut App, event: Event) {
    match event {
        Event::Read(Ok(hooks)) => {
            let reopen = app.hooks.open;
            app.hooks.hooks = hooks;
            app.hooks.open = true;
            app.hooks.error = None;
            if !reopen {
                reset_highlight(app);
            }
            settle_highlight(app);
        }
        Event::Read(Err(error)) => add_error(app, &format!("Failed to read hooks: {error}")),
        Event::Reread(_) if !app.hooks.open => {}
        Event::Reread(Ok(hooks)) => {
            app.hooks.hooks = hooks;
            settle_highlight(app);
        }
        Event::Reread(Err(error)) => app.hooks.error = Some(error),
        Event::Changed {
            change,
            name,
            path,
            scope,
            kind,
            answer,
        } => {
            app.hooks.saving = false;
            let stored = answer.is_ok();
            crate::telemetry::hook_updated(app, change.action(), &scope, &kind, stored);
            match answer {
                Ok(hooks) => {
                    app.hooks.hooks = hooks;
                    app.hooks.form = None;
                    app.hooks.confirm = None;
                    app.hooks.error = None;
                    let shown = crate::utils::paths::collapse_home(&path);
                    let verb = change.verb();
                    add_status(app, &format!("{verb} hook {name} in {shown}. {APPLIES}"));
                    rows::highlight_hook(app, &path, &name);
                    settle_highlight(app);
                }
                Err(error) => app.hooks.error = Some(error),
            }
        }
    }
}

/// Send `method` off the main thread; the answer comes back through `wrap`.
pub(crate) fn request(
    app: &App,
    client: &Arc<Client>,
    method: &'static str,
    params: Value,
    wrap: impl FnOnce(Result<HooksList, String>) -> Event + Send + 'static,
) -> bool {
    let Some(tx) = app.command_tx.clone() else {
        return false;
    };
    let client = client.clone();
    crate::work::spawn(async move {
        let answer = match client.request(method, params).await {
            Ok(value) => serde_json::from_value(value).map_err(|error| error.to_string()),
            Err(error) => Err(describe(&error)),
        };
        crate::input::deliver(Some(tx), wrap(answer)).await;
    });
    true
}

/// Esc at the top: close, keeping the guard of a change still in flight.
pub fn close(app: &mut App) {
    app.hooks = State {
        saving: app.hooks.saving,
        ..State::default()
    };
}

/// Highlight the first hook, else the first problem, with the viewport at the top.
pub(crate) fn reset_highlight(app: &mut App) {
    let rows = rows::rows(&app.hooks);
    let first = rows
        .iter()
        .position(|row| matches!(row, Row::Hook(..)))
        .or_else(|| rows.iter().position(Row::selectable))
        .unwrap_or(0);
    app.hooks.list.select(first);
    app.hooks.list.reset_viewport();
}

/// Keep the highlight on a hook row, the nearest one at or after it.
fn settle_highlight(app: &mut App) {
    let selectable = selectable(app);
    let current = app.hooks.list.selected();
    let next = selectable
        .iter()
        .find(|index| **index >= current)
        .or(selectable.last())
        .copied()
        .unwrap_or(0);
    app.hooks.list.select(next);
}

pub(crate) fn selectable(app: &App) -> Vec<usize> {
    rows::rows(&app.hooks)
        .iter()
        .enumerate()
        .filter_map(|(index, row)| row.selectable().then_some(index))
        .collect()
}

pub fn wheel(app: &mut App, down: bool) {
    app.hooks.list.wheel(down, WHEEL_STEP);
}

fn add_status(app: &mut App, text: &str) {
    local::add_command_status(&mut app.view.transcript, &new_message_id(), text);
}

fn add_error(app: &mut App, text: &str) {
    local::add_command_error(&mut app.view.transcript, &new_message_id(), text);
}
