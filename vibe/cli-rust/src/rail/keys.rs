//! Rail keys: the focused rail's letters and steps, and the Ctrl+X and window-switch keys every rail surface shares.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::{back, enter, leave, painted, selected, switch, window_open};
use crate::app::App;
use crate::focus::Focus;
use crate::server::Client;

/// Whether `key` moves to the next (`true`) or previous (`false`) rail item: ←→ or Tab and Shift+Tab.
pub fn direction(key: &KeyEvent) -> Option<bool> {
    match key.code {
        KeyCode::BackTab => Some(false),
        KeyCode::Left if key.modifiers.is_empty() => Some(false),
        KeyCode::Right | KeyCode::Tab if key.modifiers.is_empty() => Some(true),
        _ => None,
    }
}

/// Ctrl+F grows the open window to the terminal's height, or shrinks it back.
fn is_expand_key(key: &KeyEvent) -> bool {
    key.modifiers == KeyModifiers::CONTROL && key.code == KeyCode::Char('f')
}

/// Ctrl+X always shows the rail's jump letters, wherever the rail's focus is.
pub fn is_toggle_key(key: &KeyEvent) -> bool {
    key.modifiers == KeyModifiers::CONTROL && key.code == KeyCode::Char('x')
}

/// Ctrl+X, Ctrl+F and ←→, Tab or Shift+Tab over an open window, the subagent list or the loop list, not a child view: letter the rail, expand the window, or switch windows.
pub fn nav_key(app: &mut App, client: &Arc<Client>, key: &KeyEvent) -> bool {
    // A child view is no rail surface: only Esc leaves it.
    let child_view = app.subagents.viewed_subagent_id.is_some();
    let surface =
        matches!(app.focus(), Focus::RailWindow | Focus::SubagentList) || super::loop_list(app);
    // The loop list toggles its size even when `/loop` opened it without a rail chip.
    let loops = app.focus() == Focus::Loops && app.loops.form.is_none();
    if child_view || !(surface || loops) {
        return false;
    }
    if surface && is_toggle_key(key) {
        enter(app);
        return true;
    }
    // Tasks' focused search field keeps Ctrl+F, ←→ and Tab for its caret.
    if crate::tasks_panel::typing(app) {
        return false;
    }
    if crate::transcript_search::is_open_key(key)
        && !crate::transcript_search::is_open(app)
        && super::items(app).contains(&super::Item::Search)
    {
        super::open_recorded(app, client, super::Item::Search, "shortcut");
        return true;
    }
    if is_expand_key(key) {
        app.rail.expanded = !app.rail.expanded;
        // A `/loop` manager opened without its chip has no open item, but is the loop window.
        let window = super::open_item(app).unwrap_or(super::Item::Loops);
        crate::telemetry::rail_window_toggled(app, app.rail.expanded, window);
        return true;
    }
    // Transcript search keeps ←→ and Tab for its caret while focused, while still allowing Ctrl+F above.
    if crate::transcript_search::typing(app) {
        return false;
    }
    if !surface {
        return false;
    }
    let Some(right) = direction(key) else {
        return false;
    };
    switch(app, client, right);
    true
}

/// Keys the focused rail owns; any other key leaves it and reaches the prompt.
pub fn handle_key(app: &mut App, client: &Arc<Client>, key: &KeyEvent) -> bool {
    // Over an open window, any key after Ctrl+X hides the jump letters, and Ctrl+X over them only hides them; the bare rail always shows them.
    let letters = std::mem::take(&mut app.rail.letters);
    if is_toggle_key(key) {
        if !letters {
            enter(app);
        }
        return true;
    }
    let window_open = window_open(app);
    let chorded = key
        .modifiers
        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER);
    let letter = match key.code {
        // Shift is how some layouts (e.g. AZERTY) type `/`.
        KeyCode::Char('/') if !chorded => Some('/'),
        KeyCode::Char(letter) if key.modifiers.is_empty() => Some(letter),
        _ => None,
    };
    // On the conversation its item keys come first; the jump letters, which none of them use, still work.
    if !window_open && crate::session_nav::active(app) {
        if crate::session_nav::handle_key(app, client, key) {
            return true;
        }
        if letter.is_some_and(|letter| jump(app, client, letter)) {
            return true;
        }
        leave(app);
        return false;
    }
    // Its last item left before the frame pruned it: Esc only leaves, any other key reaches the prompt.
    if super::items(app).is_empty() && app.rail.chrome.is_none() {
        leave(app);
        return key.code == KeyCode::Esc;
    }
    if !window_open {
        if super::nav::handle_key(app, client, key) {
            return true;
        }
        if letter.is_some_and(|letter| jump(app, client, letter)) {
            return true;
        }
        leave(app);
        return false;
    }
    let vim = match key.code {
        KeyCode::Char('h') if key.modifiers.is_empty() => Some(false),
        KeyCode::Char('l') if key.modifiers.is_empty() => Some(true),
        _ => None,
    };
    // Over an open window, ←→, Tab and Shift+Tab, or h/l switch windows, as they do inside it.
    if let Some(right) = direction(key).or(vim) {
        switch(app, client, right);
        return true;
    }
    if painted(app).is_empty() || (letter.is_none() && !key.modifiers.is_empty()) {
        back(app);
        return true;
    }
    match key.code {
        KeyCode::Enter | KeyCode::Char(' ') if key.modifiers.is_empty() => {
            if let Some(item) = selected(app) {
                super::open_recorded(app, client, item, "navigation");
            }
        }
        KeyCode::Esc | KeyCode::Down if key.modifiers.is_empty() => back(app),
        _ if letter.is_some_and(|ch| jump(app, client, ch)) => {}
        _ => back(app),
    }
    true
}

/// Open the item `letter` names, if the rail shows it, else move to the title or footer target it names and activate it, leaving the conversation, while no window is open.
fn jump(app: &mut App, client: &Arc<Client>, letter: char) -> bool {
    let item = painted(app)
        .into_iter()
        .find(|item| item.letter() == letter)
        .or_else(|| {
            (letter == super::Item::Search.letter()
                && super::items(app).contains(&super::Item::Search))
            .then_some(super::Item::Search)
        });
    let Some(item) = item else {
        return !window_open(app) && super::nav::jump(app, client, letter);
    };
    super::open_recorded(app, client, item, "navigation");
    true
}
