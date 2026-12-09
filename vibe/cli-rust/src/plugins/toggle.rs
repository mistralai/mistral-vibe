//! `/plugins` `e` and `d`: turn the highlighted plugin on or off.

use std::sync::Arc;

use super::rows::{self, Row};
use super::{request, State};
use crate::app::App;
use crate::server::Client;

/// `e` on a plugin that is off, `d` on one the session runs: write the config, then reload.
pub(super) fn toggle(app: &mut App, client: &Arc<Client>, enabled: bool) {
    if app.plugins.reloading || app.plugins.viewing.is_some() {
        return;
    }
    let Some(name) = target(&app.plugins, enabled) else {
        return;
    };
    let folder = request::Folder::of(app);
    app.plugins.reloading = request::spawn(app, client, move |client, session_id| async move {
        request::set_enabled(&client, &session_id, &folder, &name, enabled).await
    });
}

/// The highlighted plugin `e` (`enabled`) or `d` acts on; none when its switch is fixed.
pub fn target(state: &State, enabled: bool) -> Option<String> {
    let row = rows::rows(state).get(state.list.selected())?.clone();
    let name = match (&row, enabled) {
        (Row::Entry(_), false) | (Row::Off(_), true) => rows::row_name(state, &row)?,
        _ => return None,
    };
    let fixed = state.catalog.fixed.iter().any(|fixed| fixed == name);
    (!fixed).then(|| name.to_owned())
}
