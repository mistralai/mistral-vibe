//! Loading-line key hints, gated by the state their keys dispatch on.

use ratatui::text::Span;

use crate::app::{App, Status};
use crate::hints::{action, key, Hint};
use crate::input::{ctrl_c, esc};
use crate::message_queue;
use crate::ui::{hint_line, interrupt_keys};

const CANCEL_LAST_QUEUED: Hint = (key::CTRL_C, action::CANCEL_LAST_QUEUED);
const CANCEL_WAITING_COMMAND: Hint = (key::ESC, action::CANCEL_WAITING_COMMAND);
const RUN_WAITING_COMMAND: Hint = (key::TAB, action::RUN_WAITING_COMMAND);
const COMPACT_NOW: Hint = (key::ENTER, action::COMPACT_NOW);

/// The queue's own keys, on its `» Queued` header so the loading line keeps room for the rail.
pub fn queue(app: &App) -> Vec<Hint> {
    const STEER: Hint = (key::ENTER, action::STEER);
    let background = app.view.command_loading && app.session.shell_operation_id.is_none();
    let hidden = app.picker_focused()
        || app.subagents.viewed_subagent_id.is_some()
        || crate::rail::window_open(app)
        || app.queue.selected.is_some();
    let removable = message_queue::has_removable(app);
    let waiting = crate::commands::waiting::next_command(app).is_some();
    if background || hidden || !(removable || waiting) {
        return Vec::new();
    }
    let text = app.chat_input.full_text();
    let composer = crate::input::composer_reachable(app);
    let generating = matches!(app.session.status, Status::Generating { .. });
    let steer = composer && generating && text.trim().is_empty() && message_queue::can_steer(app);
    let cancel = ctrl_c::step(app) == ctrl_c::Step::DropQueued;
    let command = composer && esc::step(app) == esc::Step::CancelCommand;
    let run_now = crate::commands::gate::tab_runs(app);
    let compact_now =
        composer && text.trim().is_empty() && crate::commands::compact_queue::runs_now(app);
    [
        (command, CANCEL_WAITING_COMMAND),
        (run_now, RUN_WAITING_COMMAND),
        (steer, STEER),
        (compact_now, COMPACT_NOW),
        (cancel, CANCEL_LAST_QUEUED),
    ]
    .into_iter()
    .filter_map(|(shown, hint)| shown.then_some(hint))
    .collect()
}

/// A running turn or shell command's interrupt; the queue's keys sit on its header (see [`queue`]).
pub(super) fn running(app: &App) -> Vec<Hint> {
    interrupt_keys::interrupt(app)
        .map(|keys| vec![(keys, action::INTERRUPT)])
        .unwrap_or_default()
}

/// Push `(prefix key to action · …)`; only `(prefix)` without hints, nothing without either.
pub(super) fn push(spans: &mut Vec<Span<'static>>, prefix: String, hints: &[Hint]) {
    let muted = hint_line::action_style();
    if hints.is_empty() {
        let prefix = prefix.trim_end();
        if !prefix.is_empty() {
            spans.push(Span::styled(format!("({prefix})"), muted));
        }
        return;
    }
    spans.push(Span::styled(format!("({prefix}"), muted));
    spans.extend(hint_line::inline_spans(hints));
    spans.push(Span::styled(")", muted));
}

#[cfg(test)]
mod tests;
