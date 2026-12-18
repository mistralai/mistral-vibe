//! Composer actions planned for one Normal-, Visual- or Insert-mode key.

use crossterm::event::KeyEvent;

use crate::chat_input::Action;

/// Where the caret lands once an edit's text is in.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Land {
    /// At the edit's start.
    #[default]
    Start,
    /// Just past the inserted text.
    End,
    /// On the inserted text's last character.
    Last,
    /// On the first non-blank of the line starting at this offset.
    Line(usize),
}

/// The byte range `from..to` replaced by `text` as one undoable edit.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Edit {
    pub from: usize,
    pub to: usize,
    pub text: String,
    pub land: Land,
}

/// What the composer does with one key: fill the register, move, edit, undo or redo, handle `keys` as if pressed, then move.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Plan {
    /// The byte range the unnamed register takes before the edit, and whether it holds whole lines.
    pub register: Option<(usize, usize, bool)>,
    /// Copy the register to the clipboard too (Visual `y`).
    pub copy: bool,
    pub caret: Option<usize>,
    /// `$`: `j` and `k` then keep the caret at line ends.
    pub eol: bool,
    pub edit: Option<Edit>,
    /// Where undo and redo put the caret back, when not at the edit's start.
    pub undo_at: Option<usize>,
    /// `Action::Undo` or `Action::Redo`, and how many times.
    pub restore: Option<(Action, usize)>,
    pub keys: Vec<KeyEvent>,
    /// `keys` came with a count (`3j`, even `1j`) or from Visual mode, so they stop at the draft's edge instead of
    /// recalling history.
    pub counted: bool,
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

    /// Delete `from..to` into the register.
    pub(super) fn delete(from: usize, to: usize) -> Self {
        let (from, to) = (from.min(to), from.max(to));
        Self {
            register: (from != to).then_some((from, to, false)),
            ..Self::edit(from, to, String::new(), Land::Start)
        }
    }

    pub(super) fn insert(at: usize, text: String, land: Land) -> Self {
        Self::edit(at, at, text, land)
    }

    pub(super) fn edit(from: usize, to: usize, text: String, land: Land) -> Self {
        let (from, to) = (from.min(to), from.max(to));
        Self {
            edit: (from != to || !text.is_empty()).then_some(Edit {
                from,
                to,
                text,
                land,
            }),
            ..Self::default()
        }
    }

    pub(super) fn restore(action: Action, times: usize) -> Self {
        Self {
            restore: Some((action, times)),
            ..Self::default()
        }
    }
}
