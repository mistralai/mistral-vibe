//! Keys on a conversation item: ↑↓ walk items, → unfolds or enters, ← folds or leaves, Space/Enter toggles, `c` `m` `r` act; Enter retries an interrupt.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent};

use super::{current, focus, Kind};
use crate::app::App;
use crate::hints::{action, key, Hint};
use crate::server::Client;

/// Keys the cursor owns on the conversation; Down past the newest item hands it to the chips and the input box.
pub fn handle_key(app: &mut App, client: &Arc<Client>, key: &KeyEvent) -> bool {
    // Shift+Tab walks back like Up, and never reaches the composer's policy cycle.
    let back_tab = key.code == KeyCode::BackTab;
    if !key.modifiers.is_empty() && !back_tab {
        return false;
    }
    match key.code {
        KeyCode::Up | KeyCode::Char('k') | KeyCode::BackTab => {
            step(app, false);
        }
        KeyCode::Down | KeyCode::Char('j') | KeyCode::Tab => {
            if !step(app, true) {
                super::leave(app);
                crate::rail::nav::below_conversation(app);
            }
        }
        KeyCode::Right | KeyCode::Char('l') => unfold(app),
        KeyCode::Left | KeyCode::Char('h') => fold(app),
        KeyCode::Enter => super::activate(app, client),
        KeyCode::Char(' ') => {
            if let Some(item) = current(app).filter(|item| item.folds).cloned() {
                super::toggle(app, &item.key);
            }
        }
        KeyCode::Char('c') => super::copy_shown(app),
        KeyCode::Char('m') => super::copy_source(app),
        KeyCode::Char('r') => super::rewind(app, client),
        KeyCode::Esc => crate::rail::leave(app),
        _ => return false,
    }
    true
}

/// ↑↓: the previous or next item; false when Down is already on the newest. Up on the oldest scrolls home, which pages older history in, as scrolling does.
fn step(app: &mut App, down: bool) -> bool {
    let items = &app.session_nav.items;
    // Before the first frame lists the items, the cursor has nowhere to go yet.
    let Some(at) = current(app).and_then(|item| items.iter().position(|i| i.key == item.key))
    else {
        return true;
    };
    let next = match down {
        true if at + 1 < items.len() => at + 1,
        true => return false,
        false if at == 0 => {
            app.view.scroll = u16::MAX;
            app.view.scroll_target = u16::MAX;
            return true;
        }
        false => at - 1,
    };
    let key = items[next].key.clone();
    focus(app, key);
    true
}

/// →: unfold a folded item; on an open group, step onto its first member.
fn unfold(app: &mut App) {
    let Some(item) = current(app).filter(|item| item.folds).cloned() else {
        return;
    };
    if !item.open {
        super::toggle(app, &item.key);
        return;
    }
    if item.kind.is_group() {
        app.session_nav.entering = Some(item.key);
        app.session_nav.reveal = true;
    }
}

/// ←: fold an open item, else step back onto the group it sits in.
fn fold(app: &mut App) {
    let Some(item) = current(app).cloned() else {
        return;
    };
    if item.folds && item.open {
        super::toggle(app, &item.key);
        return;
    }
    if let Some(parent) = item.parent {
        focus(app, parent);
    }
}

/// The input box border's keys for the item under the cursor: only the actions it offers.
pub fn hints(app: &App) -> Option<Vec<Hint>> {
    let item = current(app)?;
    // ←→ only act on what folds and inside a group.
    let arrows = match item.folds || item.parent.is_some() {
        true => key::ALL_ARROWS,
        false => key::NAV,
    };
    let mut hints = vec![(arrows, action::NAVIGATE)];
    match (super::child_session(app, item).is_some(), item.folds) {
        (true, true) => hints.extend([(key::ENTER, action::OPEN), (key::SPACE, action::TOGGLE)]),
        (true, false) => hints.push((key::ENTER, action::OPEN)),
        (false, true) => hints.push((key::SPACE_ENTER, action::TOGGLE)),
        (false, false) if super::retryable(app, item) => hints.push((key::ENTER, action::RETRY)),
        (false, false) => {}
    }
    // `c` and `m` show only when they have text to copy; an answer's Markdown copies exactly when its text does.
    let copyable = super::copyable(app, item);
    if copyable {
        hints.push(("c", action::COPY));
    }
    if copyable && item.kind == Kind::Assistant {
        hints.push(("m", action::COPY_MARKDOWN));
    }
    if item.kind == Kind::User {
        hints.push(("r", action::REWIND));
    }
    hints.push((key::ESC, action::LEAVE));
    Some(hints)
}
