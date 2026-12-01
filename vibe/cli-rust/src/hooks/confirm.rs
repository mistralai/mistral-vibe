//! A hook's deletion, waiting for the user to confirm it; Delete is focused only once the user moves to it.

use std::sync::Arc;

use serde_json::json;

use super::{request, rows, Change, Event};
use crate::app::App;
use crate::server::{method, Client};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Confirm {
    pub name: String,
    pub path: String,
    pub version: String,
    pub scope: String,
    pub kind: String,
    pub delete_focused: bool,
}

/// `x`: ask to confirm deleting the highlighted hook of an editable file.
pub fn ask(app: &mut App) {
    let Some((file, hook)) = rows::highlighted(&app.hooks).filter(|(file, _)| file.editable) else {
        return;
    };
    let confirm = Confirm {
        name: hook.name.clone(),
        path: file.path.clone(),
        version: file.version.clone(),
        scope: file.scope.clone(),
        kind: hook.kind.clone(),
        delete_focused: false,
    };
    app.hooks.error = None;
    app.hooks.confirm = Some(confirm);
}

/// Enter: delete when Delete is focused, else go back to the list.
pub fn answer(app: &mut App, client: &Arc<Client>) {
    let Some(confirm) = app.hooks.confirm.clone() else {
        return;
    };
    if !confirm.delete_focused {
        app.hooks.confirm = None;
        return;
    }
    if app.hooks.saving {
        return;
    }
    let params = json!({
        "cwd": app.session.cwd,
        "path": confirm.path,
        "expectedVersion": confirm.version,
        "name": confirm.name,
    });
    let wrap = move |answer| Event::Changed {
        change: Change::Deleted,
        name: confirm.name,
        path: confirm.path,
        scope: confirm.scope,
        kind: confirm.kind,
        answer,
    };
    app.hooks.saving = request(app, client, method::HOOKS_DELETE, params, wrap);
}
