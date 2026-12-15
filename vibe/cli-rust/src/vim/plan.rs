//! Composer actions planned for one Normal- or Insert-mode key.

use crossterm::event::KeyEvent;

use crate::chat_input::Action;

/// What the composer does with one key: move, delete or replace, undo or redo, handle `keys` as if pressed, then move.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Plan {
    pub caret: Option<usize>,
    /// The byte range replaced (or deleted when `None`) as one undoable edit.
    pub replace: Option<(usize, usize, Option<char>)>,
    /// `Action::Undo` or `Action::Redo`.
    pub restore: Option<Action>,
    pub keys: Vec<KeyEvent>,
    /// The caret after `keys`.
    pub after: Option<usize>,
}

impl Plan {
    pub(super) fn keys(keys: Vec<KeyEvent>) -> Self {
        Self {
            keys,
            ..Self::default()
        }
    }

    pub(super) fn caret(at: usize) -> Self {
        Self {
            caret: Some(at),
            ..Self::default()
        }
    }

    pub(super) fn delete(from: usize, to: usize) -> Self {
        Self::edit(from, to, None)
    }

    pub(super) fn replace(from: usize, to: usize, with: char) -> Self {
        Self::edit(from, to, Some(with))
    }

    fn edit(from: usize, to: usize, with: Option<char>) -> Self {
        Self {
            replace: (from != to).then(|| (from.min(to), from.max(to), with)),
            ..Self::default()
        }
    }

    pub(super) fn restore(action: Action) -> Self {
        Self {
            restore: Some(action),
            ..Self::default()
        }
    }
}
