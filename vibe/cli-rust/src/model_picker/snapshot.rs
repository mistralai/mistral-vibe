//! The picker's model snapshot, refreshed from each runtime the server sends.

use serde_json::Value;

use super::{current_row, rows, selected_alias, Row, UNPINNED_ACTIVE_MODEL};
use crate::app::{App, ModelOption};
use crate::thinking_picker::THINKING_LEVELS;

/// Refresh the model snapshot from a `runtime/read`/`runtime/updated` value
/// (shape `{runtime: {config: {...}}}`), so the picker reflects live config.
pub fn apply_runtime(app: &mut App, response: &Value) {
    let Some(config) = crate::server::RuntimeSnapshot::config(response) else {
        return;
    };
    list_changed(app, |app| {
        let (locked, models): (Vec<_>, Vec<_>) = config
            .models
            .into_iter()
            .partition(|m| m.requires.is_some());
        app.model_picker.locked = locked.into_iter().filter_map(model_option).collect();
        let models: Vec<ModelOption> = models.into_iter().filter_map(model_option).collect();
        let alias = config.default_model_alias;
        app.model_picker.default_display_name = models
            .iter()
            .find(|model| model.alias == alias)
            .map_or_else(|| alias.clone(), |model| model.display_name.clone());
        app.model_picker.models = models;
        app.model_picker.current_model = config.active_model.map(|m| m.alias).unwrap_or_default();
        app.model_picker.is_pinned = config.active_model_pinned;
        app.model_picker.default_alias = alias;
    });
}

/// Apply a change to what the picker lists (a runtime or an account read): under the open
/// picker, keep the highlighted model and count the locked models it newly lists.
pub fn list_changed(app: &mut App, change: impl FnOnce(&mut App)) {
    if !app.model_picker.open {
        return change(app);
    }
    let highlighted = selected_alias(app);
    change(app);
    keep_highlight(app, highlighted.as_deref());
    super::locked::rendered(app);
}

/// After the list changed under the open picker, highlight the row that was highlighted. When
/// its model left the list, highlight the current choice instead of whatever row slid into its
/// place, so Enter never picks a model the user did not highlight.
fn keep_highlight(app: &mut App, alias: Option<&str>) {
    let rows = rows(app);
    let index = rows.iter().position(|row| match row {
        Row::Default => alias == Some(UNPINNED_ACTIVE_MODEL),
        Row::Model(i) => alias == Some(app.model_picker.models[*i].alias.as_str()),
        Row::Locked(i) => alias == Some(app.model_picker.locked[*i].alias.as_str()),
        Row::Note | Row::Gap | Row::NeedsApiKey | Row::UpgradeToUse => false,
    });
    let current = current_row(app);
    let fallback = alias.and_then(|_| {
        let current = rows.iter().position(|row| Some(*row) == current);
        current.or_else(|| rows.iter().position(Row::selectable))
    });
    let selected = app.model_picker.list.selected();
    match index.or(fallback) {
        Some(index) => app.model_picker.list.highlight(index),
        None if selected >= rows.len() => {
            app.model_picker.list.select(rows.len().saturating_sub(1))
        }
        None => {}
    }
}

fn model_option(model: crate::server::ModelView) -> Option<ModelOption> {
    if model.alias.is_empty() {
        return None;
    }
    // Older servers omit the per-model set; fall back to the canonical five (ADR 0014).
    let thinking_levels = match model.thinking_levels.is_empty() {
        true => THINKING_LEVELS.iter().map(|it| it.to_string()).collect(),
        false => model.thinking_levels,
    };
    Some(ModelOption {
        display_name: model.display_name.unwrap_or_else(|| model.alias.clone()),
        alias: model.alias,
        thinking: model.thinking.unwrap_or_default(),
        thinking_levels,
        missing_api_key: model.missing_api_key,
        cost_budget_available: model.cost_budget_available,
    })
}
