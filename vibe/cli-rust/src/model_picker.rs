//! `/model` picker state: a leading Default
//! (unpinned) row plus one row per configured model, current row marked, no live
//! preview. A `/` fuzzy filter narrows the rows. A pick chains straight into
//! `/thinking`, which writes both at once.

use std::sync::Arc;

use crossterm::event::{KeyEvent, MouseEvent};
use serde_json::Value;

use crate::app::{App, ModelOption, Severity};
use crate::config_write::Scope;
use crate::event_handler;
use crate::option_list::Click;
use crate::provider_key::Then;
use crate::search_field::{self, Press};
use crate::selection::RegionId;
use crate::server::Client;
use crate::thinking_picker::{self, ModelPick};

mod catalog_check;
mod locked;
mod rows;
mod snapshot;
pub use catalog_check::CHECKING_LABEL;
pub use locked::{copy_link as copy_upgrade_link, UPGRADE_TO_USE_LABEL};
pub use locked::{highlighted as highlighted_locked, note, Offer, OPENING_NOTE, SWITCH_KEY_NOTE};
pub use rows::rows;
pub use snapshot::{apply_runtime, list_changed};

/// Alias persisted for the Default (unpinned) row.
pub const UNPINNED_ACTIVE_MODEL: &str = "";

/// Label of the Default row, and its search text.
pub const DEFAULT_LABEL: &str = "Default";
/// Row shown when the filter matches nothing.
pub const NO_MATCHES_LABEL: &str = "No matching models";
/// Heading of the models whose provider key is missing, listed last.
pub const NEEDS_API_KEY_LABEL: &str = "Add an API key to use";

/// One visible row of the picker.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Row {
    /// The unpinned Default entry.
    Default,
    /// A model of `ModelPicker::models`.
    Model(usize),
    /// A model of `ModelPicker::locked`: Enter opens the upgrade link, never picks it.
    Locked(usize),
    /// The filter matched nothing; cannot take the highlight.
    Note,
    /// The blank line above a group heading; cannot take the highlight.
    Gap,
    /// Heads the models whose provider key is missing; cannot take the highlight.
    NeedsApiKey,
    /// Heads the locked models; cannot take the highlight.
    UpgradeToUse,
}

impl Row {
    pub fn selectable(&self) -> bool {
        !matches!(
            self,
            Self::Note | Self::Gap | Self::NeedsApiKey | Self::UpgradeToUse
        )
    }
}

/// A `/config` field write's server answer, applied on the main thread.
pub enum Event {
    /// Runtime returned by `config/write`.
    Written(Value),
    /// The write failed; the message names the field and the server's reason.
    Failed(String),
    /// The catalog check opening the picker answered, whatever its outcome.
    Checked,
}

/// Apply the server's answer.
pub fn apply_event(app: &mut App, event: Event) {
    match event {
        Event::Written(runtime) => event_handler::apply_runtime_value(app, &runtime),
        Event::Failed(message) => crate::notices::inline(app, Severity::Error, &message),
        Event::Checked => {
            app.model_picker.checks_in_flight = app.model_picker.checks_in_flight.saturating_sub(1);
        }
    }
}

/// Pick the highlighted model, asking first for its missing provider key over the open picker;
/// a locked model is never picked.
pub fn select(app: &mut App, client: &Arc<Client>, scope: Scope) {
    if locked::select(app, scope) {
        return;
    }
    let Some(alias) = selected_alias(app) else {
        return;
    };
    let then = Then::Pick {
        scope,
        alias: alias.clone(),
    };
    if !crate::provider_key::ask(app, &target_of(app, &alias), then) {
        pick(app, client, scope, alias);
    }
}

/// Hand `alias`'s model to the thinking picker, opened at once on its
/// levels; nothing is written until that picker commits or is dismissed. A
/// model that cannot be resolved has no levels to offer and is written alone.
pub fn pick(app: &mut App, client: &Arc<Client>, scope: Scope, alias: String) {
    let searched = !app.model_picker.search.query.trim().is_empty();
    app.model_picker.open = false;
    app.model_picker.search = search_field::Search::default();
    let target = target_of(app, &alias);
    let option = app.model_picker.models.iter().find(|m| m.alias == target);
    let Some((thinking, levels)) = option.map(|m| (m.thinking.clone(), m.thinking_levels.clone()))
    else {
        let pick = ModelPick {
            alias,
            target: String::new(),
            scope,
            searched,
        };
        thinking_picker::commit_model(app, client, &pick);
        return;
    };
    let pick = ModelPick {
        alias,
        target,
        scope,
        searched,
    };
    thinking_picker::open_for_model(app, pick, thinking, levels);
}

/// The model an alias runs: the default model for the Default row.
fn target_of(app: &App, alias: &str) -> String {
    match alias {
        UNPINNED_ACTIVE_MODEL => app.model_picker.default_alias.clone(),
        _ => alias.to_owned(),
    }
}

/// Open the picker highlighted on the current choice, and check the catalog
/// for models a plan upgrade unlocked.
pub fn open(app: &mut App, client: &Arc<Client>) {
    app.model_picker.search = search_field::Search::default();
    app.model_picker.list = crate::option_list::OptionList::new(current_index(app));
    app.model_picker.open = true;
    app.model_picker.opened_upgrade = None;
    app.model_picker.rendered_upsells.clear();
    crate::model_selection::opened(app, crate::model_selection::Picker::Model);
    locked::rendered(app);
    catalog_check::start(app, client);
}

/// Pre-selected row: the current choice's row, else `0` (Default).
fn current_index(app: &App) -> usize {
    let current = current_row(app);
    rows(app)
        .iter()
        .position(|row| Some(*row) == current)
        .unwrap_or(0)
}

/// The current choice's row: Default when unpinned, else the pinned model's, locked or not.
pub fn current_row(app: &App) -> Option<Row> {
    let picker = &app.model_picker;
    if !picker.is_pinned {
        return Some(Row::Default);
    }
    let index =
        |models: &[ModelOption]| models.iter().position(|m| m.alias == picker.current_model);
    index(&picker.models)
        .map(Row::Model)
        .or_else(|| index(&picker.locked).map(Row::Locked))
}

/// Move the highlight up/down by one over the visible rows, wrapping at the ends.
pub fn navigate(app: &mut App, down: bool) {
    let rows = rows(app);
    app.model_picker.list.step(down, rows.len(), true, |index| {
        rows.get(index).is_some_and(Row::selectable)
    });
}

/// The alias to persist for the highlighted row (`""` for Default); none on the no-match note.
pub fn selected_alias(app: &App) -> Option<String> {
    match rows(app).get(app.model_picker.list.selected())? {
        Row::Model(i) => Some(app.model_picker.models[*i].alias.clone()),
        Row::Locked(i) => Some(app.model_picker.locked[*i].alias.clone()),
        Row::Default => Some(UNPINNED_ACTIVE_MODEL.to_owned()),
        Row::Note | Row::Gap | Row::NeedsApiKey | Row::UpgradeToUse => None,
    }
}

/// Close the picker without persisting (Esc / cancel).
pub fn cancel(app: &mut App) {
    app.model_picker.open = false;
    app.model_picker.search = search_field::Search::default();
}

/// Route a key through the search field; false when the list handles it.
pub fn handle_search_key(app: &mut App, key: &KeyEvent) -> bool {
    search_field::handle_key(&mut app.model_picker.search, key).handled(|| highlight_first_row(app))
}

/// Paste into the search field; ignored when it is not focused.
pub fn paste_search(app: &mut App, text: &str) {
    if !search_field::paste(&mut app.model_picker.search, text) {
        return;
    }
    highlight_first_row(app);
}

/// A changed filter highlights its first selectable row: when it matches only
/// models missing their key, the first row is their heading.
fn highlight_first_row(app: &mut App) {
    app.model_picker.list.reset();
    if let Some(first) = rows(app).iter().position(Row::selectable) {
        app.model_picker.list.select(first);
    }
}

/// A click on the search row focuses the field.
pub fn focus_search(app: &mut App) {
    app.model_picker.search.focused = true;
    app.model_picker.list.reset_viewport();
}

/// A press on the search field focuses it; a press on a row leaves the field;
/// a click on the highlighted row confirms, like Enter.
pub fn mouse(app: &mut App, event: MouseEvent, client: &Arc<Client>) {
    let at = (event.column, event.row);
    let click = crate::mouse::option_gesture(app, event, RegionId::BottomApp, |app| {
        &mut app.model_picker.list
    });
    let on_option = app.model_picker.list.index_at(at).is_some();
    if search_field::press(&mut app.model_picker.search, &event, true, on_option) == Press::Field {
        focus_search(app);
        return;
    }
    if matches!(click, Some(Click::Confirm(_))) {
        select(app, client, Scope::Saved);
    }
}
