//! Rewind past the loaded history: scroll home so older pages load, and move on once one lands.

use std::sync::Arc;

use crate::app::App;
use crate::focus::Focus;
use crate::server::Client;

/// Scroll the transcript home, which pages older history in; with none left, only a highlighted first message scrolls home.
pub(super) fn page(app: &mut App, highlighted: bool) {
    app.rewind.older = app.view.transcript.history_before_cursor().is_some();
    if app.rewind.older || highlighted {
        app.view.scroll = u16::MAX;
        app.view.scroll_target = u16::MAX;
    }
}

/// An older page landed: a rewind waiting on it walks back, while its panel or the empty prompt that asked is still there.
pub fn page_landed(app: &mut App, client: &Arc<Client>) {
    let empty_prompt = app.focus() == Focus::Composer && app.chat_input.full_text().is_empty();
    if std::mem::take(&mut app.rewind.older) && (app.rewind.open || empty_prompt) {
        super::prev(app, client);
    }
}
