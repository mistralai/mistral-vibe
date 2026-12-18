//! What holds an action back now: one answer for submit, the waiting list, Tab and every busy hint.

use super::{drops_queue, is_side_channel, parse, waits_for_jobs};
use crate::app::{App, Status};
use crate::server::GoalStatus;

/// Why an action cannot run yet, in the order the checks apply.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Blocker {
    /// The session is starting, or failed to.
    Starting,
    /// An interrupt is still taking its prompt back.
    TakeBack,
    /// A `/clear` the screen already shows waits for the server.
    Clear,
    /// A `!` command waits or runs.
    Shell,
    /// An active goal starts its next turn by itself.
    Goal,
    /// A turn runs.
    Turn,
    /// A compaction, a clear, a retry or a summary is in flight.
    Operation,
    /// The paused queue holds prompts the action would drop.
    HeldQueue,
    /// Prompts are queued ahead of it.
    Queue,
}

impl Blocker {
    /// The busy hint, completing `… cannot be queued — `.
    pub fn hint(self) -> &'static str {
        match self {
            Self::HeldQueue => "send the held prompts with Enter or remove them first.",
            Self::Clear => "wait for the new conversation to start.",
            _ => "wait for the current job to finish.",
        }
    }
}

/// What holds the slash command back now; `None` when it runs at once.
pub fn command(app: &App, command: &str) -> Option<Blocker> {
    held(app, command, false)
}

/// What holds the slash command back once Tab interrupted the turn: the server then holds the queue.
fn past_turn(app: &App, command: &str) -> Option<Blocker> {
    held(app, command, true)
}

fn held(app: &App, command: &str, past_turn: bool) -> Option<Blocker> {
    if matches!(app.session.status, Status::Starting | Status::Failed) {
        return Some(Blocker::Starting);
    }
    if app.session.take_back_sent {
        return Some(Blocker::TakeBack);
    }
    if super::clear::blocks(app) {
        return Some(Blocker::Clear);
    }
    if !is_side_channel(command) {
        if shell_in_flight(app) {
            return Some(Blocker::Shell);
        }
        // Between a goal's turns the session looks idle for a moment.
        if goal_running(app) {
            return Some(Blocker::Goal);
        }
    }
    job_with(app, command, past_turn)
}

/// The job that holds the slash command back: a side-channel one waits only for an operation it conflicts with.
pub fn job(app: &App, command: &str) -> Option<Blocker> {
    job_with(app, command, false)
}

fn job_with(app: &App, command: &str, past_turn: bool) -> Option<Blocker> {
    // An action on the history waits for the operation in flight, even overdue: one runs at a time.
    if app.operation.is_some() && matches!(command, "/clear" | "/compact" | "/retry" | "/rewind") {
        return Some(Blocker::Operation);
    }
    if is_side_channel(command) {
        let waits = crate::operation::blocks(app) && waits_for_jobs(command);
        return waits.then_some(Blocker::Operation);
    }
    busy(app, drops_queue(command), past_turn)
}

/// What holds back an action that needs an idle session; a paused queue holds back only one that drops it.
pub fn busy(app: &App, drops_queue: bool, past_turn: bool) -> Option<Blocker> {
    if !past_turn && matches!(app.session.status, Status::Generating { .. }) {
        return Some(Blocker::Turn);
    }
    if super::clear::blocks(app) {
        return Some(Blocker::Clear);
    }
    if crate::operation::blocks(app) {
        return Some(Blocker::Operation);
    }
    if app.queue.paused || (past_turn && !app.queue.is_empty()) {
        return drops_queue.then_some(Blocker::HeldQueue);
    }
    (!app.queue.is_empty()).then_some(Blocker::Queue)
}

/// What holds a `!` command back: one running, a busy session, then startup.
pub fn shell(app: &App) -> Option<Blocker> {
    if app.session.shell_operation_id.is_some() {
        return Some(Blocker::Shell);
    }
    // Its entry would land on a session an operation may still replace, even overdue.
    if app.operation.is_some() {
        return Some(Blocker::Operation);
    }
    let starting = matches!(app.session.status, Status::Starting | Status::Failed);
    busy(app, true, false).or(starting.then_some(Blocker::Starting))
}

/// Whether Tab runs the first waiting command now, as its hint says: Esc would cancel it,
/// and only the running turn Tab interrupts or prompts the server then holds stand before it.
pub fn tab_runs(app: &App) -> bool {
    let Some(command) = super::waiting::next_command(app).and_then(parse) else {
        return false;
    };
    app.session.active_turn_id.is_some()
        && crate::input::composer_reachable(app)
        && crate::input::esc::step(app) == crate::input::esc::Step::CancelCommand
        && past_turn(app, command).is_none()
}

/// Whether a typed command such as `/config` would run at once, and the session can be left.
pub fn idle(app: &App) -> bool {
    !matches!(app.session.status, Status::Starting | Status::Failed)
        && !shell_in_flight(app)
        && busy(app, false, false).is_none()
}

/// A `!` command is waiting for the session or still running.
pub fn shell_in_flight(app: &App) -> bool {
    app.session.shell_operation_id.is_some() || super::waiting::has_shell(app)
}

/// An active goal starts its next turn by itself once a turn ends.
pub fn goal_running(app: &App) -> bool {
    crate::goal::status(app) == Some(GoalStatus::Active)
}
