//! `/config` settings screen state and value formatting.

mod dynamic;
mod groups;
mod mouse;
mod nav;
mod voice_toggle;

use crate::server::method;
use crate::server::Client;
use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::Value;
use std::sync::Arc;
use tokio::sync::mpsc;

use crate::app::{App, Severity};
pub use crate::config_fields::{ConfigField, Loaded};
use crate::model_picker;
use crate::search_field::{self, Outcome, Search};
use crate::ui::notice::Notice;
pub use groups::{group_of, members, pane, selected as selected_group, Group, Pane, COMMON};
pub use mouse::{handle_editor_mouse, handle_group_mouse, handle_mouse};
pub use nav::open_group;

pub fn open(
    app: &mut App,
    client: &Arc<Client>,
    tx: &mpsc::Sender<Loaded>,
    initial_path: Option<&'static str>,
) {
    app.config_screen.initial_path = initial_path;
    app.config_screen.fields.clear();
    app.config_screen.list.reset();
    app.config_screen.group_list.reset();
    app.config_screen.pane = Pane::Settings;
    app.config_screen.search = Search::default();
    app.config_screen.edit = None;
    app.config_screen.status = None;
    app.config_screen.details = Default::default();
    app.config_screen.loading = true;
    app.config_screen.open = true;
    if let Some(session_id) = app.session.session_id.clone() {
        load(session_id, client, tx, true);
    }
}
/// Read the fields; a failed read is reported, or dropped when `report` is off.
pub fn load(session_id: String, client: &Arc<Client>, tx: &mpsc::Sender<Loaded>, report: bool) {
    let client = client.clone();
    let tx = tx.clone();
    crate::work::spawn(async move {
        let params = serde_json::json!({ "sessionId": session_id });
        let loaded = match client.request(method::CONFIG_FIELDS_READ, params).await {
            Ok(value) => crate::config_fields::parse(&value),
            Err(error) => Loaded {
                error: Some(crate::server::request_error::describe(&error)),
                ..Loaded::default()
            },
        };
        if report || loaded.error.is_none() {
            let _ = tx.send(loaded).await;
        }
    });
}
pub fn apply_loaded(app: &mut App, mut loaded: Loaded) {
    if let Some(error) = loaded.error.take() {
        app.config_screen.loading = false;
        if app.config_screen.open {
            let message = format!("Failed to load settings: {error}");
            crate::notices::failed(app, &message);
        }
        return;
    }
    voice_toggle::record(app, &loaded);
    let index = app.config_screen.list.selected();
    let initial = app
        .config_screen
        .initial_path
        .take()
        .and_then(|path| loaded.fields.iter().find(|field| field.path == path));
    let path = initial
        .or_else(|| filtered(app).get(index).copied())
        .map(|field| field.path.clone());
    let group = initial
        .map(|field| group_of(field).to_owned())
        .or_else(|| groups::selected(app).map(|group| group.name.clone()));
    for field in &mut loaded.fields {
        dynamic::apply_choices(app, field);
    }
    let edit_layer = app
        .config_screen
        .edit
        .as_ref()
        .map(|edit| app.config_screen.targets.get(edit.target).cloned());
    app.config_screen.groups = groups::build(&loaded.fields, &loaded.groups);
    app.config_screen.fields = loaded.fields;
    app.config_screen.targets = loaded.targets;
    crate::config_edit::reloaded(app, edit_layer);
    let screen = &mut app.config_screen;
    let kept = group.and_then(|name| screen.groups.iter().position(|group| group.name == name));
    screen.group_list.highlight(kept.unwrap_or(0));
    let fields = filtered(app);
    app.config_screen.list.highlight(
        path.and_then(|path| fields.iter().position(|field| field.path == path))
            .unwrap_or_else(|| index.min(fields.len().saturating_sub(1))),
    );
    app.config_screen.loading = false;
}

pub fn filtered(app: &App) -> Vec<&ConfigField> {
    use crate::utils::fuzzy;
    use std::cmp::Reverse;

    let query = app.config_screen.search.query.trim();
    if query.is_empty() {
        let fields = &app.config_screen.fields;
        return match groups::selected(app) {
            Some(group) => members(fields, &group.name).collect(),
            None => fields.iter().collect(),
        };
    }
    let mut scored: Vec<_> = app
        .config_screen
        .fields
        .iter()
        .filter_map(|field| {
            let name = fuzzy::score(query, &field.name)
                .max(fuzzy::score(query, &field.label))
                .unwrap_or(0);
            let description = fuzzy::score(query, &field.description).unwrap_or(0);
            // Names carry twice the description weight, without rounding.
            let score = (name * 2).max(description);
            (score > 0).then_some((score, field))
        })
        .collect();
    if scored.len() <= 5 {
        // Popular fields get a 1.25x boost only in the merged list.
        scored.sort_by_key(|(score, field)| Reverse(score * if field.popular { 5 } else { 4 }));
    } else {
        scored.sort_by_key(|(score, field)| (!field.popular, Reverse(*score)));
    }
    scored.into_iter().map(|(_, field)| field).collect()
}

pub fn handle_key(app: &mut App, client: &Arc<Client>, tx: &mpsc::Sender<Loaded>, key: KeyEvent) {
    if app.config_screen.edit.is_some() {
        crate::config_edit::handle_key(app, client, tx, key);
        return;
    }
    if key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('r') {
        reset_selected(app, client, tx);
        return;
    }
    match search_field::handle_key(&mut app.config_screen.search, &key) {
        Outcome::Pass => {}
        Outcome::Consumed => return,
        Outcome::Filtered => return query_changed(app),
    }
    let plain = !key
        .modifiers
        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER);
    match key.code {
        KeyCode::Esc if !nav::back(app) => close(app),
        // Shift+↑↓ scrolls the details, as on the Sessions page's preview.
        KeyCode::Up | KeyCode::Down if key.modifiers == KeyModifiers::SHIFT => app
            .config_screen
            .details
            .scroll_by(key.code == KeyCode::Down, 1),
        KeyCode::Up => nav::step(app, false),
        KeyCode::Down => nav::step(app, true),
        KeyCode::Char('k') if plain => nav::step(app, false),
        KeyCode::Char('j') if plain => nav::step(app, true),
        KeyCode::PageUp => nav::page(app, false),
        KeyCode::PageDown => nav::page(app, true),
        KeyCode::Tab | KeyCode::BackTab => nav::focus(app, None),
        KeyCode::Left => nav::focus(app, Some(Pane::Groups)),
        KeyCode::Right => nav::focus(app, Some(Pane::Settings)),
        KeyCode::Enter if pane(app) == Pane::Groups => nav::focus(app, Some(Pane::Settings)),
        KeyCode::Enter => edit_selected(app),
        _ => {}
    }
}

fn query_changed(app: &mut App) {
    app.config_screen.list.reset();
    app.config_screen.pane = Pane::Settings;
}

pub fn handle_paste(app: &mut App, text: String) {
    if app.config_screen.edit.is_some() {
        crate::config_edit::paste(app, text);
        return;
    }
    if search_field::paste(&mut app.config_screen.search, &text) {
        query_changed(app);
    }
}

fn close(app: &mut App) {
    app.config_screen.open = false;
    app.config_screen.search = Search::default();
    app.config_screen.edit = None;
    crate::selection::scrolled(app);
}

fn selected(app: &App) -> Option<ConfigField> {
    if pane(app) == Pane::Groups {
        return None;
    }
    filtered(app)
        .get(app.config_screen.list.selected())
        .cloned()
        .cloned()
}

pub(super) fn edit_selected(app: &mut App) {
    let Some(field) = selected(app) else { return };
    crate::config_edit::open(app, field);
}

fn reset_selected(app: &mut App, client: &Arc<Client>, tx: &mpsc::Sender<Loaded>) {
    let Some(field) = selected(app) else { return };
    if !field.overridden {
        return;
    }
    let target = field
        .layers
        .first()
        .map(|(layer, _)| layer.clone())
        .unwrap_or_default();
    if !app.config_screen.targets.contains(&target) {
        let message = format!(
            "'{}' is pinned by {}; nothing to clear.",
            field.name,
            origin_label(&target)
        );
        app.config_screen.status = Some(Notice::new(Severity::Warning, &message, None));
        return;
    }
    write(app, client, tx, field, "remove", Value::Null, target);
}

pub(crate) fn origin_label(origin: &str) -> String {
    match origin {
        "default" => "defaults".to_owned(),
        "overrides" => "temporary".to_owned(),
        "environment" => "env".to_owned(),
        "admin" => "your administrator".to_owned(),
        origin if origin.ends_with("-toml") => {
            format!("{} config", origin.trim_end_matches("-toml"))
        }
        origin => origin.to_owned(),
    }
}

pub(crate) fn write(
    app: &App,
    client: &Arc<Client>,
    tx: &mpsc::Sender<Loaded>,
    field: ConfigField,
    op: &str,
    value: Value,
    target: String,
) {
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let client = client.clone();
    let tx = tx.clone();
    let events_tx = app.events.clone();
    let op = op.to_owned();
    crate::work::spawn(async move {
        let ops = vec![serde_json::json!(
            {"op": op, "path": field.path, "value": value, "targetLayer": target}
        )];
        let reason = if op == "set" {
            "config screen edit"
        } else {
            "config screen reset"
        };
        let event = match crate::config_write::write(&client, &session_id, ops, reason).await {
            Ok(result) => model_picker::Event::Written(result),
            Err(err) => {
                tracing::warn!(%err, path = %field.path, "settings update failed");
                let verb = if op == "set" { "save" } else { "reset" };
                let layer = origin_label(&target);
                model_picker::Event::Failed(format!(
                    "Failed to {verb} {} ({layer}): {err}",
                    field.name
                ))
            }
        };
        let failed = matches!(event, model_picker::Event::Failed(_));
        crate::input::deliver(events_tx, event).await;
        // A failed write may still have moved layers; its notice already reports the failure.
        load(session_id, &client, &tx, !failed);
    });
}
