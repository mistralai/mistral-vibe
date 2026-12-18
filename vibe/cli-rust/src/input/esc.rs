//! Esc on the composer: [`step`] picks what the key does, for the handler and the key hints alike.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent};

use crate::app::{App, Status};
use crate::commands::{shell, submission, waiting};
use crate::focus::Focus;
use crate::server::Client;
use crate::turn_summary::NarratorState;
use crate::{completion_manager, message_queue, reverse_search, subagents, turn_summary};

/// What Esc does, in the order the composer tries the steps.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Step {
    /// An open code preview, a focused surface other than the composer (see `dispatch_key`), or vim Insert mode (see `vim::route`) takes Esc first.
    Taken,
    LeaveList,
    CancelReverseSearch,
    CancelRecording,
    QueueSelection,
    EndQueueEdit,
    ShowMainChat,
    DismissCompletion,
    LeaveSideChat,
    AwaitSwitch,
    InterruptShell,
    CloseTodo,
    CancelCommand,
    InterruptTurn,
    StopNarrator,
    Escape,
}

impl Step {
    /// Whether the step interrupts the running shell command or turn.
    pub fn interrupts(self) -> bool {
        matches!(self, Step::InterruptShell | Step::InterruptTurn)
    }
}

/// The first step that applies to `app`.
pub fn step(app: &App) -> Step {
    let composer = super::composer_reachable(app);
    let viewing = app.subagents.viewed_subagent_id.is_some();
    let vim = crate::vim::takes_esc(app) && crate::vim::owns(app, &KeyCode::Esc.into());
    let routed = matches!(app.focus(), Focus::Composer | Focus::SubagentList);
    let preview = crate::code_preview::open(app);
    let searching = app.reverse_search.is_some() && !super::composer_hidden(app);
    let selecting = app.queue.selected.is_some() && !app.queue.editing;
    [
        (preview || !routed || vim, Step::Taken),
        // Esc on the list in main chat hands focus back with Main highlighted.
        (app.subagents.list.focused && !viewing, Step::LeaveList),
        (searching, Step::CancelReverseSearch),
        (app.recording_active(), Step::CancelRecording),
        (composer && selecting, Step::QueueSelection),
        (composer && app.queue.editing, Step::EndQueueEdit),
        (viewing, Step::ShowMainChat),
        (completion_manager::is_open(app), Step::DismissCompletion),
        (app.side_question.open, Step::LeaveSideChat),
        // The server is opening a session: it lands whatever is pressed, so Esc waits for it.
        (crate::sessions_page::switching(app), Step::AwaitSwitch),
        (
            app.session.shell_operation_id.is_some(),
            Step::InterruptShell,
        ),
        // Only a docked panel owns Esc; a dropped column must not swallow the interrupt.
        (app.todo_sidebar.docked(), Step::CloseTodo),
        // A deferred slash command goes before the turn it waits for: Esc cancels it, the next Esc interrupts.
        (waiting::next_command(app).is_some(), Step::CancelCommand),
        (
            matches!(app.session.status, Status::Generating { .. }),
            Step::InterruptTurn,
        ),
        // An active narrator stops without arming the double-escape.
        (
            app.narrator.state != NarratorState::Idle,
            Step::StopNarrator,
        ),
    ]
    .into_iter()
    .find_map(|(applies, step)| applies.then_some(step))
    .unwrap_or(Step::Escape)
}

/// Run the step for Esc `key` on the composer.
pub fn run(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    let step = step(app);
    debug_assert_ne!(
        step,
        Step::Taken,
        "Esc reached the composer past its routing"
    );
    if step == Step::LeaveList {
        return subagents::leave_list(app);
    }
    app.chat_input.last_keystroke = Some(crate::clock::now());
    match step {
        Step::Taken | Step::LeaveList => {}
        Step::CancelReverseSearch => _ = reverse_search::cancel(app),
        Step::CancelRecording => app.cancel_recording(),
        Step::QueueSelection => message_queue::handle_selection_key(app, client, key),
        Step::EndQueueEdit => message_queue::end_edit(app, client),
        Step::ShowMainChat => {
            app.overlays.last_escape = None;
            subagents::show_main_chat(app, true);
        }
        Step::DismissCompletion => {
            completion_manager::dismiss(app);
            app.overlays.last_escape = None;
        }
        Step::LeaveSideChat => {
            app.overlays.last_escape = None;
            crate::side_question::close(app);
        }
        Step::AwaitSwitch => app.overlays.last_escape = None,
        Step::InterruptShell => {
            shell::interrupt(app, client);
            app.overlays.last_escape = Some(crate::clock::now());
        }
        Step::CloseTodo => _ = app.todo_sidebar.close(),
        Step::CancelCommand => {
            waiting::cancel_command(app);
            app.overlays.last_escape = None;
        }
        Step::InterruptTurn => {
            submission::interrupt_turn(app, client);
            app.overlays.last_escape = Some(crate::clock::now());
        }
        Step::StopNarrator => _ = turn_summary::cancel(app),
        Step::Escape => super::handle_escape(app, client),
    }
}
