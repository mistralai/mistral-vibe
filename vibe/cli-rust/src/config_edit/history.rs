//! Undo and redo for the editor's draft: a typed word or a run of deletes is one step, not the composer's timed batches.

use super::ConfigEdit;
use crate::chat_input::Action;

/// Steps kept for undo; older ones drop.
const MAX_STEPS: usize = 100;

type Snapshot = (String, usize, Option<usize>);

#[derive(Default)]
pub struct DraftHistory {
    undo: Vec<Snapshot>,
    redo: Vec<Snapshot>,
    /// The run the last edit belongs to: the next edit of the same run joins its step.
    run: Option<Run>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Run {
    Word,
    Delete,
}

fn snapshot(edit: &ConfigEdit) -> Snapshot {
    (edit.draft.clone(), edit.cursor, edit.anchor)
}

fn restore(edit: &mut ConfigEdit, (draft, cursor, anchor): Snapshot) {
    edit.draft = draft;
    edit.cursor = cursor;
    edit.anchor = anchor;
    edit.error = None;
}

/// Take Undo and Redo; note an edit before `action` changes the draft. True when the action was handled here.
pub(super) fn handle(edit: &mut ConfigEdit, action: &Action) -> bool {
    match action {
        Action::Undo => step(edit, true),
        Action::Redo => step(edit, false),
        action if action.is_edit() => {
            let run = match action {
                Action::Insert(c) if !c.is_whitespace() => Some(Run::Word),
                Action::DeleteLeft | Action::DeleteRight if edit.anchor.is_none() => {
                    Some(Run::Delete)
                }
                _ => None,
            };
            if run.is_none() || run != edit.history.run {
                record(edit);
            }
            edit.history.run = run;
            return false;
        }
        _ => {
            edit.history.run = None;
            return false;
        }
    }
    true
}

/// A caret move: the next edit starts a new step.
pub(super) fn end_run(edit: &mut ConfigEdit) {
    edit.history.run = None;
}

/// Note the draft as an undo step before a paste or a cut changes it.
pub(super) fn record(edit: &mut ConfigEdit) {
    let now = snapshot(edit);
    let history = &mut edit.history;
    history.run = None;
    history.redo.clear();
    if history.undo.last() != Some(&now) {
        history.undo.push(now);
    }
    if history.undo.len() > MAX_STEPS {
        history.undo.remove(0);
    }
}

fn step(edit: &mut ConfigEdit, back: bool) {
    let now = snapshot(edit);
    let history = &mut edit.history;
    history.run = None;
    let (from, to) = match back {
        true => (&mut history.undo, &mut history.redo),
        false => (&mut history.redo, &mut history.undo),
    };
    if let Some(previous) = from.pop() {
        to.push(now);
        restore(edit, previous);
    }
}
