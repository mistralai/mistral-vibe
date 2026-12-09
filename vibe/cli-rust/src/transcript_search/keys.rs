//! Key, paste and mouse handling for the conversation search rail window.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseEvent};

use crate::app::App;
use crate::option_list::{Click, OptionList};
use crate::search_field::{self, Outcome, Press};
use crate::selection::RegionId;

use super::{cancel, confirm, current_hit, is_open, jump, sync};

/// Ctrl+/ across layouts and protocols: `/` (QWERTY), `Ctrl+Shift+:` (AZERTY CSI-u), `Ctrl(+Shift)+'7'` (legacy 0x1f / QWERTZ / Nordic), and `Ctrl+'_'`.
pub fn is_open_key(key: &KeyEvent) -> bool {
    if !key.modifiers.contains(KeyModifiers::CONTROL)
        || key
            .modifiers
            .intersects(KeyModifiers::ALT | KeyModifiers::SUPER)
    {
        return false;
    }
    let shift = key.modifiers.contains(KeyModifiers::SHIFT);
    matches!(key.code, KeyCode::Char('/' | '7' | '_')) || (key.code == KeyCode::Char(':') && shift)
}

/// Handle a key press while the search window is open; returns `true` when consumed.
pub fn handle_key(app: &mut App, key: KeyEvent) -> bool {
    sync(app);
    if key.code == KeyCode::Esc || is_open_key(&key) {
        cancel(app);
        return true;
    }
    let ctrl = key.modifiers == KeyModifiers::CONTROL;
    if ctrl && key.code == KeyCode::Char('p') {
        step(app, false);
        return true;
    }
    if ctrl && key.code == KeyCode::Char('n') {
        step(app, true);
        return true;
    }
    if app.transcript_search.search.focused {
        match search_field::handle_key(&mut app.transcript_search.search, &key) {
            Outcome::Consumed => return true,
            Outcome::Filtered => {
                on_query_changed(app);
                return true;
            }
            Outcome::Pass => {}
        }
    }
    match key.code {
        KeyCode::Up => step(app, false),
        KeyCode::Down => step(app, true),
        KeyCode::PageUp => page(app, false),
        KeyCode::PageDown => page(app, true),
        KeyCode::Enter => confirm(app),
        _ => {}
    }
    true
}

/// Paste into the search field while open.
pub fn paste(app: &mut App, text: &str) -> bool {
    if !is_open(app) || !search_field::paste(&mut app.transcript_search.search, text) {
        return false;
    }
    on_query_changed(app);
    true
}

/// Route mouse clicks inside the search window: input keeps focus, row previews, highlight confirms.
pub fn mouse(app: &mut App, event: MouseEvent) {
    if search_field::press(&mut app.transcript_search.search, &event, true, false) == Press::Field {
        return;
    }
    let click = crate::mouse::option_gesture(app, event, RegionId::RailWindow, |app| {
        &mut app.transcript_search.list
    });
    match click {
        Some(Click::Highlight(_)) => {
            if let Some(hit) = current_hit(app).cloned() {
                jump::reveal(app, &hit);
            }
        }
        Some(Click::Confirm(_)) => confirm(app),
        None => {}
    }
}

/// Move highlight by one match (wrapping) and scroll the transcript to it.
pub fn step(app: &mut App, down: bool) {
    let count = app.transcript_search.hits.len();
    if count == 0 {
        return;
    }
    app.transcript_search.list.step(down, count, true, |_| true);
    if let Some(hit) = current_hit(app).cloned() {
        jump::reveal(app, &hit);
    }
}

fn page(app: &mut App, down: bool) {
    let count = app.transcript_search.hits.len();
    if count == 0 {
        return;
    }
    let rows = usize::from(app.transcript_search.list_area.height.max(1));
    app.transcript_search.list.page(down, count, rows);
    if let Some(hit) = current_hit(app).cloned() {
        jump::reveal(app, &hit);
    }
}

fn on_query_changed(app: &mut App) {
    app.transcript_search.list = OptionList::new(0);
    sync(app);
}
