//! The rewind panel's summarize options and the instructions typed on them.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::target::Target;
use super::{options, Step};
use crate::app::App;
use crate::operation::Operation;
use crate::server::{Client, PublicSessionState};
use crate::transcript::local;

/// A summary refused while background processes run: what reopens the panel to stop them.
pub struct Refused {
    pub target: Target,
    pub scope: Scope,
    /// The instructions as typed, sent again with the summary.
    pub instructions: String,
}

/// Which side of the highlighted message a summary replaces.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Scope {
    /// The message and everything after it.
    FromHere,
    /// Everything before the message.
    UpToHere,
}

impl Scope {
    pub const fn label(self) -> &'static str {
        match self {
            Self::FromHere => "Summarize from here",
            Self::UpToHere => "Summarize up to here",
        }
    }

    /// The `scope` of `session/rewind/summarize`.
    pub const fn wire(self) -> &'static str {
        match self {
            Self::FromHere => "from_here",
            Self::UpToHere => "up_to_here",
        }
    }

    /// What the panel says the option will summarize.
    pub const fn description(self) -> &'static str {
        match self {
            Self::FromHere => "This message and the ones after it will be summarized.",
            Self::UpToHere => "Messages before this one will be summarized.",
        }
    }

    fn of(label: &str) -> Option<Self> {
        [Self::FromHere, Self::UpToHere]
            .into_iter()
            .find(|scope| scope.label() == label)
    }
}

/// The summarize options the action step offers: "up to here" only below the first message,
/// and none on a goal's start, since a summary anchors on a user message.
pub(super) fn labels(app: &App) -> impl Iterator<Item = &'static str> {
    let on_message = !on_goal_start(app);
    let up_to = (on_message && app.rewind.has_earlier).then_some(Scope::UpToHere);
    [on_message.then_some(Scope::FromHere), up_to]
        .into_iter()
        .flatten()
        .map(Scope::label)
}

/// Whether the highlighted rewind target is a goal's "Goal set" line rather than a message.
fn on_goal_start(app: &App) -> bool {
    app.rewind
        .entry_id
        .as_deref()
        .and_then(|id| app.view.transcript.entry_raw(id))
        .is_some_and(crate::transcript::rewind_targets::is_goal_start)
}

/// The scope of the option labelled `label` on the action step, if it summarizes.
pub(super) fn scope_of(app: &App, label: &str) -> Option<Scope> {
    (app.rewind.step == Step::Action)
        .then(|| Scope::of(label))
        .flatten()
}

/// The scope of the highlighted option, if it summarizes: its row holds the instructions field.
pub fn highlighted(app: &App) -> Option<Scope> {
    let options = options(app);
    scope_of(app, options.get(app.rewind.list.selected())?)
}

/// Edit the instructions with a printable key or Backspace while a summarize option is highlighted.
pub(super) fn edit_instructions(app: &mut App, key: &KeyEvent) -> bool {
    if highlighted(app).is_none() {
        return false;
    }
    match key.code {
        KeyCode::Char(c)
            if !key
                .modifiers
                .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER) =>
        {
            app.rewind.instructions.push(c);
        }
        KeyCode::Backspace => {
            app.rewind.instructions.pop();
        }
        _ => return false,
    }
    true
}

/// Apply a `session/rewind/summarize` answer: rebuild the history it left, or settle the
/// status row `status_id` on why it failed.
pub(super) fn apply(
    app: &mut App,
    client: &Arc<Client>,
    status_id: &str,
    operation: &Operation,
    scope: Scope,
    state: Result<Box<PublicSessionState>, String>,
) {
    let live = crate::operation::finish(app, operation);
    // A newer summary owns the panel; with none in flight, the session left ended this one.
    if live || app.operation.is_none() {
        app.rewind.sending = false;
    }
    match state {
        // A stale reply, or the user left the session meanwhile: it must not rebuild the history.
        Ok(_) if !live || !app.is_session(&operation.session_id) => {}
        Ok(state) => {
            // Up to here keeps the later turns, and the host their todo list.
            let keeps_todos = scope == Scope::UpToHere;
            super::done::rebuild(app, client, true, keeps_todos, *state);
        }
        Err(message) => {
            let message = crate::utils::text::bounded_message(&message);
            let text = format!("Error: {message}");
            local::settle_status(&mut app.view.transcript, status_id, &text);
        }
    }
}
