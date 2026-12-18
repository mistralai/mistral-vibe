//! The Ctrl+C ladder: [`step`] picks what the key does, for the handler and the key hints alike.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use crate::app::{App, Status};
use crate::commands::{shell, stress, submission};
use crate::focus::Focus;
use crate::quit_manager::QuitConfirmKey;
use crate::server::Client;
use crate::turn_summary::NarratorState;
use crate::{completion_manager, message_queue, question_input, reverse_search, turn_summary};

/// What Ctrl+C does, in ladder order.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Step {
    Exit,
    CopyProxyField,
    CopyConfigField,
    CancelRecording,
    StopStress,
    CancelReverseSearch,
    QueueSelection,
    CopyInput,
    CloseRailWindow,
    LeaveRail,
    ClosePicker,
    CloseSessionsPage,
    AwaitSwitch,
    CloseLoops,
    ClearInput,
    DenyApproval,
    CancelQuestion,
    StopNarrator,
    DropQueued,
    InterruptShell,
    InterruptTurn,
    InterruptSubagent,
    ArmQuit,
}

impl Step {
    /// Whether the step interrupts the running shell command, turn or viewed subagent.
    pub fn interrupts(self) -> bool {
        matches!(
            self,
            Step::InterruptShell | Step::InterruptTurn | Step::InterruptSubagent
        )
    }
}

/// The first step that applies to `app`.
pub fn step(app: &App) -> Step {
    let focus = app.focus();
    let composer = super::composer_reachable(app);
    let viewing = app.subagents.viewed_subagent_id.is_some();
    let confirmed = app.quit.is_confirmed(QuitConfirmKey::CtrlC);
    let selecting = app.queue.selected.is_some() && !app.queue.editing;
    let picker_over_answer = crate::rail::picker_over_answer(app);
    [
        // The crash notice says "Press Ctrl+C to exit": nothing is left to copy, cancel or confirm.
        (app.server_closed, Step::Exit),
        (
            focus == Focus::OidcMigration && app.oidc_migration.is_forced_open(),
            Step::Exit,
        ),
        (focus == Focus::ProxySetup, Step::CopyProxyField),
        (app.recording_active(), Step::CancelRecording),
        (stress::running(app), Step::StopStress),
        (
            focus == Focus::Config && crate::config_edit::has_selection(app),
            Step::CopyConfigField,
        ),
        (
            composer && app.reverse_search.is_some(),
            Step::CancelReverseSearch,
        ),
        // Queue selection takes Ctrl+C to remove the highlighted prompt (ADR 0013).
        (composer && selecting, Step::QueueSelection),
        (
            super::composer_owns_key(app) && super::has_selected_input(app),
            Step::CopyInput,
        ),
        // A rail window hides the composer, so it closes before an unseen draft is cleared or a subagent view arms quit.
        (crate::rail::closes_window(app), Step::CloseRailWindow),
        // The rail set over an approval or a question hides it, so Ctrl+C comes back to it like Esc, never rejecting it unseen.
        (crate::rail::over_answer(app), Step::LeaveRail),
        // A picker navigation mode opened over the approval or question it set aside hides the composer too, so it closes as its Esc would.
        (
            picker_over_answer && crate::rail::picker_leaves_box(app),
            Step::ClosePicker,
        ),
        (focus == Focus::SessionsPage, Step::CloseSessionsPage),
        // The server is opening a session the page picked: it lands whatever is pressed, so Ctrl+C neither cancels it nor arms quit meanwhile.
        (crate::sessions_page::switching(app), Step::AwaitSwitch),
        (focus == Focus::Loops, Step::CloseLoops),
        (viewing && confirmed, Step::Exit),
        // A child view hides the draft: Ctrl+C answers the box covering it or interrupts the viewed subagent as Main does its own turn, else arms the quit.
        (viewing && focus == Focus::Approval, Step::DenyApproval),
        (viewing && focus == Focus::Question, Step::CancelQuestion),
        (
            viewing && crate::subagents::stop::viewed_stoppable(app),
            Step::InterruptSubagent,
        ),
        (viewing, Step::ArmQuit),
        (!app.chat_input.full_text().is_empty(), Step::ClearInput),
        (confirmed, Step::Exit),
        // Such a picker holding input only arms quit, never rejecting the box it covers.
        (picker_over_answer, Step::ArmQuit),
        // A turn shows its approval or question over any picker.
        (app.approval.open, Step::DenyApproval),
        (app.question_app.open, Step::CancelQuestion),
        (
            app.narrator.state != NarratorState::Idle,
            Step::StopNarrator,
        ),
        // A picker hides the queue and the turn behind it, so never drop or interrupt them.
        (app.picker_focused(), Step::ArmQuit),
        (message_queue::has_removable(app), Step::DropQueued),
        (
            app.session.shell_operation_id.is_some(),
            Step::InterruptShell,
        ),
        (
            matches!(app.session.status, Status::Generating { .. }),
            Step::InterruptTurn,
        ),
    ]
    .into_iter()
    .find_map(|(applies, step)| applies.then_some(step))
    .unwrap_or(Step::ArmQuit)
}

/// Run the step for Ctrl+C `key`; true means the application should exit.
pub fn run(app: &mut App, client: &Arc<Client>, key: KeyEvent) -> bool {
    app.chat_input.normalize_positions();
    let esc = KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE);
    match step(app) {
        Step::Exit => {
            crate::oidc_migration::cancel_for_exit(app, client);
            return true;
        }
        Step::CopyProxyField => _ = crate::proxy_setup::copy_selection(app, false),
        Step::CopyConfigField => _ = crate::config_edit::copy_selection(app),
        Step::CancelRecording => app.cancel_recording(),
        Step::StopStress => _ = stress::stop(app),
        Step::CancelReverseSearch => _ = reverse_search::cancel(app),
        Step::QueueSelection => message_queue::handle_selection_key(app, client, key),
        Step::CopyInput => _ = super::copy_selected_input(app),
        Step::CloseRailWindow => _ = crate::rail::close_window(app),
        Step::LeaveRail => crate::rail::leave(app),
        Step::ClosePicker => _ = crate::rail::leave_box(app, client),
        Step::CloseSessionsPage => crate::sessions_page::close(app, client),
        Step::AwaitSwitch => {}
        Step::CloseLoops => crate::loops::close(app),
        Step::ClearInput => {
            crate::composer_history::clear(app);
            super::reset_history_state(app);
            completion_manager::input_changed(app);
            app.quit.cancel_confirmation();
        }
        Step::DenyApproval => crate::approval::handle_key(app, client, esc),
        Step::CancelQuestion => question_input::handle_key(app, client, esc),
        Step::StopNarrator => _ = turn_summary::cancel(app),
        Step::DropQueued => _ = message_queue::pop_last(app, client),
        Step::InterruptShell => shell::interrupt(app, client),
        Step::InterruptTurn => submission::interrupt_turn(app, client),
        Step::InterruptSubagent => crate::subagents::stop::interrupt_viewed(app, client),
        Step::ArmQuit => super::request_quit_confirmation(app, QuitConfirmKey::CtrlC),
    }
    false
}

#[cfg(test)]
mod tests;
