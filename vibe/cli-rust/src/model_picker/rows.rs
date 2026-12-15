//! The picker's visible rows: usable models, then the locked ones, then those missing their key.

use std::cmp::Reverse;

use super::{locked, Row, DEFAULT_LABEL};
use crate::app::{App, ModelOption};
use crate::utils::fuzzy;

/// The visible rows: with an empty query the Default row then every model in
/// config order; with a query the matches, best fuzzy score first, or a single
/// note row when nothing matches. Either way the locked models, then the models
/// whose provider key is missing, come last, each group under its own heading.
pub fn rows(app: &App) -> Vec<Row> {
    let (mut rows, mut locked, mut needing_key) = (Vec::new(), Vec::new(), Vec::new());
    for row in ranked_rows(app) {
        match row {
            Row::Locked(_) => locked.push(row),
            _ if needs_api_key(app, row) => needing_key.push(row),
            _ => rows.push(row),
        }
    }
    group(&mut rows, Row::UpgradeToUse, locked);
    group(&mut rows, Row::NeedsApiKey, needing_key);
    rows
}

fn group(rows: &mut Vec<Row>, heading: Row, members: Vec<Row>) {
    if members.is_empty() {
        return;
    }
    if !rows.is_empty() {
        rows.push(Row::Gap);
    }
    rows.push(heading);
    rows.extend(members);
}

fn needs_api_key(app: &App, row: Row) -> bool {
    matches!(row, Row::Model(i) if app.model_picker.models[i].missing_api_key.is_some())
}

fn ranked_rows(app: &App) -> Vec<Row> {
    let picker = &app.model_picker;
    let candidates = (0..picker.models.len())
        .map(|i| (Row::Model(i), &picker.models[i]))
        .chain(
            locked::listed(app)
                .into_iter()
                .map(|i| (Row::Locked(i), &picker.locked[i])),
        );
    let query = picker.search.query.trim();
    if query.is_empty() {
        let mut rows = vec![Row::Default];
        rows.extend(candidates.map(|(row, _)| row));
        return rows;
    }
    let mut scored: Vec<(i64, Row)> = Vec::new();
    if let Some(score) = fuzzy::score(query, DEFAULT_LABEL) {
        scored.push((score, Row::Default));
    }
    scored.extend(
        candidates.filter_map(|(row, model)| model_score(query, model).map(|score| (score, row))),
    );
    if scored.is_empty() {
        return vec![Row::Note];
    }
    scored.sort_by_key(|(score, _)| Reverse(*score));
    scored.into_iter().map(|(_, row)| row).collect()
}

/// Best fuzzy score of a model's display name and alias.
fn model_score(query: &str, model: &ModelOption) -> Option<i64> {
    [
        fuzzy::score(query, &model.display_name),
        fuzzy::score(query, &model.alias),
    ]
    .into_iter()
    .flatten()
    .max()
}
