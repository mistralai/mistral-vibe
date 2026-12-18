//! Rewind past the loaded history: scroll home so older pages load, and move on once one lands.

use std::sync::Arc;

use crate::app::App;
use crate::commands::submission;
use crate::focus::Focus;
use crate::server::Client;

/// Stop waiting on an older history page, releasing the top pin rewind held.
pub fn cancel_older(app: &mut App) {
    if std::mem::take(&mut app.rewind.older) {
        app.view.top_pin = None;
    }
    app.rewind.warn_empty = false;
}

/// Scroll the transcript home, which pages older history in; with none left, only a highlighted first message scrolls home.
pub(super) fn page(app: &mut App, highlighted: bool, warn_empty: bool) {
    app.rewind.older = crate::older_history::pending(app);
    app.rewind.warn_empty = app.rewind.older && warn_empty;
    if app.rewind.older || highlighted {
        app.view.scroll = u16::MAX;
        app.view.scroll_target = u16::MAX;
        app.view.top_pin = app.rewind.older.then_some(u16::MAX);
        return;
    }
    if warn_empty {
        super::warn_no_targets(app);
        app.view.to_bottom();
    }
}

/// An older page landed: a rewind waiting on it walks back, while its panel or the empty prompt that asked is still there.
pub fn page_landed(app: &mut App, client: &Arc<Client>) {
    if !std::mem::take(&mut app.rewind.older) {
        return;
    }
    let warn_empty = std::mem::take(&mut app.rewind.warn_empty);
    let ready = app.view.top_pin.is_some()
        && app.focus() == Focus::Composer
        && app.chat_input.full_text().is_empty()
        && submission::rewind_hint(app).is_none()
        && app.session.shell_operation_id.is_none();
    if app.rewind.open || ready {
        super::prev_with(app, client, warn_empty);
    }
    if !app.rewind.older {
        app.view.top_pin = None;
    }
}
