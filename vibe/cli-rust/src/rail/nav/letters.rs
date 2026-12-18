//! Navigation mode's letters for the title and footer targets, as the rail's chips have.

use std::sync::Arc;

use super::{activate, current, rows, set, Chrome, Spot};
use crate::app::App;
use crate::focus::Focus;
use crate::rail::Item;
use crate::server::Client;

impl Chrome {
    /// The letter that activates the target in navigation mode, as a chip's letter opens it.
    pub fn letter(self) -> char {
        match self {
            Chrome::Model => 'e',
            Chrome::Thinking => 'i',
            Chrome::Mode => 'a',
            Chrome::Cwd => 'w',
            Chrome::Usage => 'u',
            Chrome::Context => 'x',
        }
    }
}

/// Whether the title and footer targets show their letters: throughout navigation mode, while no window is open.
pub fn letters(app: &App) -> bool {
    app.focus() == Focus::Rail && !crate::rail::window_open(app)
}

/// Where a letter jumped from: a conversation item, a chip, or a title or footer target.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Back {
    Conversation(String),
    Item(Item),
    Chrome(Chrome),
}

/// Where the cursor is now, for a letter to come back to.
pub fn here(app: &App) -> Option<Back> {
    if crate::session_nav::active(app) {
        let item = crate::session_nav::current(app)?;
        return Some(Back::Conversation(item.key.clone()));
    }
    current(app).map(|spot| match spot {
        Spot::Item(item) => Back::Item(item),
        Spot::Chrome(chrome) => Back::Chrome(chrome),
    })
}

/// Whether the cursor will come back to the conversation or a target, which keeps the mode once the rail emptied.
pub fn returning(app: &App) -> bool {
    matches!(app.rail.back, Some(Back::Conversation(_) | Back::Chrome(_)))
}

/// Once the bare rail has the keyboard again, the cursor returns where the last letter jumped from.
pub fn restore(app: &mut App) {
    if app.focus() != Focus::Rail || crate::rail::window_open(app) {
        return;
    }
    match app.rail.back.take() {
        Some(Back::Conversation(key)) => crate::session_nav::focus(app, key),
        Some(Back::Item(item)) => set(app, Spot::Item(item)),
        Some(Back::Chrome(chrome)) => set(app, Spot::Chrome(chrome)),
        None => {}
    }
}

/// Activate the painted target `letter` names, wherever the cursor is; closing what it opened comes back there.
pub fn jump(app: &mut App, client: &Arc<Client>, letter: char) -> bool {
    let named = |spot: &Spot| matches!(spot, Spot::Chrome(chrome) if chrome.letter() == letter);
    let Some(spot) = rows(app).into_iter().flatten().find(named) else {
        return false;
    };
    let back = here(app);
    crate::session_nav::leave(app);
    set(app, spot);
    activate(app, client);
    app.rail.back = back;
    true
}
