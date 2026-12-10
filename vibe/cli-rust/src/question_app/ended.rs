//! Closing the questions of a session that stopped or was left before they were answered.

use crate::app::App;
use crate::commands::submission::new_message_id;
use crate::server::{PublicChildSession, SessionStatus};
use crate::transcript::local;

use super::{dismiss, QuestionSource};

const STOPPED_NOTICE: &str = "Question closed: the subagent stopped before you answered";

/// A child without a running turn has no open callback: its questions can no longer be answered.
pub fn on_child_updated(app: &mut App, child: &PublicChildSession) {
    if !matches!(
        child.status,
        SessionStatus::Idle | SessionStatus::Failed | SessionStatus::Archived
    ) {
        return;
    }
    if dismiss_sessions(app, |session| session == Some(child.id.as_str())) {
        local::add_command_warning(&mut app.view.transcript, &new_message_id(), STOPPED_NOTICE);
    }
}

/// Close the questions of the sessions `gone` names, open or queued, unanswered; true when any closed.
pub fn dismiss_sessions(app: &mut App, gone: impl Fn(Option<&str>) -> bool) -> bool {
    let state = &app.question_app;
    // Queued ones first: closing the open one shows the next queued question.
    let stale: Vec<QuestionSource> = state
        .pending
        .iter()
        .map(|(source, _)| source)
        .chain(state.source.iter().filter(|_| state.open))
        .filter(|QuestionSource::Callback(address)| gone(address.session_id.as_deref()))
        .cloned()
        .collect();
    for source in &stale {
        dismiss(app, source);
    }
    !stale.is_empty()
}
