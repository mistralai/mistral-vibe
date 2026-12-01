//! Closing the questions of a subagent that stopped before they were answered.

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
    let state = &app.question_app;
    // Queued ones first: closing the open one shows the next queued question.
    let stale: Vec<QuestionSource> = state
        .pending
        .iter()
        .map(|(source, _)| source)
        .chain(state.source.iter().filter(|_| state.open))
        .filter(|QuestionSource::Callback(address)| {
            address.session_id.as_deref() == Some(child.id.as_str())
        })
        .cloned()
        .collect();
    if stale.is_empty() {
        return;
    }
    for source in &stale {
        dismiss(app, source);
    }
    local::add_command_warning(&mut app.view.transcript, &new_message_id(), STOPPED_NOTICE);
}
