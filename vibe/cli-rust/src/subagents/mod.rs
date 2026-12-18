//! Sub-agents view state: the child sessions, the status list, and the viewed child.

pub mod child;
mod display;
pub mod fetch;
pub mod list;
pub mod stop;
pub mod transcripts;
mod view;

pub use child::{
    failed_message, Event, Severity, MAX_CACHED_SUBAGENT_TRANSCRIPTS, READY_MESSAGE,
    REFRESH_DEBOUNCE,
};
pub use display::StatusTone;
pub use display::{display_name, is_active, status_label, status_tone, subagent_loading_status};
pub use list::{
    active_batch, focus_first, focus_input, handle_list_key, leave_list, refresh, select,
    show_main_chat, show_subagent_chat, ListState, MAIN_SESSION_ID, MAX_ROWS,
};
pub use transcripts::{merge_history_tail, SubagentTranscripts};

pub use view::{
    active_transcript, anchor, apply_event, refresh_context_progress,
    remember_parent_instruction_from_entry, reset_views, schedule_refresh, start_refresh,
};

use std::collections::HashSet;
use std::time::Instant;

use crate::server::{PublicChildSession, SessionStatus};

/// The child sessions plus the subagent list and view state.
pub struct Subagents {
    /// Every child session, sorted by `(createdAt, id)`.
    pub sessions: Vec<PublicChildSession>,
    /// The `show_subagent_status_list` config value.
    pub status_list_enabled: bool,
    /// The child transcript shown, if any.
    pub viewed_subagent_id: Option<String>,
    /// The main session's context budget while a child view masks it
    /// (the client tracks the latest `runtime.stats`).
    pub main_tokens: (u64, u64),
    pub list: ListState,
    /// The bounded child-transcript cache.
    pub transcripts: SubagentTranscripts,
    /// A fetch was asked for while the drain was already sleeping or reading.
    pub refresh_requested: bool,
    /// The 50ms sleep deadline. Later updates must not push it forward.
    pub refresh_at: Option<Instant>,
    /// One history read at a time; a second read waits for it to land.
    pub refresh_in_flight: bool,
    /// `(child id, turn id)` the user asked to stop, at most one per child: each stop drops turns no child still runs.
    pub stop_requested: HashSet<(String, String)>,
}

impl Subagents {
    /// Upsert, keeping `(createdAt, id)` order.
    pub fn replace_child_session(&mut self, child: PublicChildSession) {
        if let Some(existing) = self.sessions.iter_mut().find(|s| s.id == child.id) {
            *existing = child;
            return;
        }
        self.sessions.push(child);
        self.sessions
            .sort_by(|a, b| (a.created_at, &a.id).cmp(&(b.created_at, &b.id)));
    }

    /// Seed the list from a snapshot.
    pub fn seed_snapshot(&mut self, children: Vec<PublicChildSession>) {
        self.sessions = children;
        self.sessions
            .sort_by(|a, b| (a.created_at, &a.id).cmp(&(b.created_at, &b.id)));
        self.prime_active();
    }

    /// Match the active set to the snapshot: its running and blocked children
    /// are active, so a later idle or failed update still announces its ready
    /// or error row; settled or gone children are not.
    pub fn prime_active(&mut self) {
        let sessions = &self.sessions;
        self.transcripts.active_session_ids.retain(|id| {
            sessions
                .iter()
                .any(|child| &child.id == id && is_active(child.status))
        });
        for child in sessions.iter().filter(|child| is_active(child.status)) {
            self.transcripts.announce_transition(child);
        }
    }

    /// The viewed child's session, if still present.
    pub fn viewed_child(&self) -> Option<&PublicChildSession> {
        let id = self.viewed_subagent_id.as_deref()?;
        self.sessions.iter().find(|session| session.id == id)
    }

    /// Whether `child` runs or waits on a turn the user has not asked to stop yet.
    pub fn stoppable(&self, child: &PublicChildSession) -> bool {
        let Some(turn) = &child.active_turn_id else {
            return false;
        };
        is_active(child.status)
            && !self
                .stop_requested
                .contains(&(child.id.clone(), turn.clone()))
    }

    /// The viewed child's own model label, when its agent type declares one.
    pub fn viewed_model(&self) -> Option<String> {
        Some(self.viewed_child()?.model.as_ref()?.label())
    }

    /// The data half of a list refresh: the rows the list renders.
    pub fn list_rows(&mut self) -> Vec<PublicChildSession> {
        self.list.selected_session_id = self.viewed_subagent_id.clone();
        let sessions = if self.status_list_enabled {
            self.sessions.clone()
        } else {
            Vec::new()
        };
        let mut rows = list::active_batch(
            &mut self.list.known_session_ids,
            &mut self.list.batch_session_ids,
            &sessions,
            self.viewed_subagent_id.as_deref(),
        );
        // Running children first, ready ones last; rows hold still while the list has focus or the mouse.
        let hovered = self.list.mouse_session_id.as_deref();
        let frozen = self.list.focused
            || hovered.is_some_and(|id| id == MAIN_SESSION_ID || rows.iter().any(|r| r.id == id));
        let previous = &self.list.rows;
        rows.sort_by_cached_key(|row| {
            let kept = frozen
                .then(|| previous.iter().position(|shown| shown.id == row.id))
                .flatten();
            let rank = match row.status {
                status if is_active(status) => 0,
                SessionStatus::Idle => 2,
                _ => 1,
            };
            (kept.unwrap_or(usize::MAX), rank)
        });
        self.list.shown = self.status_list_enabled && (self.list.shown || !rows.is_empty());
        rows
    }
}

impl Default for Subagents {
    fn default() -> Self {
        // The `show_subagent_status_list` config defaults to true.
        Self {
            sessions: Vec::new(),
            status_list_enabled: true,
            viewed_subagent_id: None,
            main_tokens: (0, 0),
            list: ListState::default(),
            transcripts: SubagentTranscripts::default(),
            refresh_requested: false,
            refresh_at: None,
            refresh_in_flight: false,
            stop_requested: HashSet::new(),
        }
    }
}
