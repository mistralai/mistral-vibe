//! Bounded LRU of child transcripts.

use std::collections::{HashMap, HashSet};

use serde_json::{json, Value};

use crate::server::{PublicChildSession, SessionStatus};
use crate::subagents::child::{
    failed_message, ChildTranscript, FetchState, Severity, MAX_CACHED_SUBAGENT_TRANSCRIPTS,
    READY_MESSAGE,
};
use crate::subagents::is_active;
use crate::transcript::local;

/// Bounded LRU of child transcripts.
#[derive(Default)]
pub struct SubagentTranscripts {
    ordered: Vec<(String, ChildTranscript)>,
    selected: Option<String>,
    pub parent_instructions: HashMap<String, Value>,
    /// Transition-driven, not pruned here: an id drops on every non-active
    /// status, so it stays bounded while the session observes its children.
    pub active_session_ids: HashSet<String>,
    pub scroll_offsets: HashMap<Option<String>, u16>,
}

impl SubagentTranscripts {
    pub fn child(&self, session_id: &str) -> Option<&ChildTranscript> {
        self.ordered
            .iter()
            .find(|(id, _)| id == session_id)
            .map(|(_, transcript)| transcript)
    }

    /// Entries currently cached, for tests.
    pub fn len(&self) -> usize {
        self.ordered.len()
    }

    pub fn is_empty(&self) -> bool {
        self.ordered.is_empty()
    }

    pub fn child_mut(&mut self, session_id: &str) -> Option<&mut ChildTranscript> {
        self.ordered
            .iter_mut()
            .find(|(id, _)| id == session_id)
            .map(|(_, transcript)| transcript)
    }

    /// Apply `show_thinking_nodes` to every cached child.
    pub fn set_show_reasoning(&mut self, show: bool) {
        for (_, child) in &mut self.ordered {
            child.transcript.set_show_reasoning(show);
        }
    }

    /// Drop the previous selection's completeness and prepared rows,
    /// keep the picked one most recent; false when not cached.
    pub fn select(&mut self, session_id: Option<&str>) -> bool {
        if self.selected.as_deref() != session_id {
            if let Some(previous) = self.selected.clone() {
                if let Some(entry) = self.child_mut(&previous) {
                    entry.history_complete = false;
                    entry.markdown_cache = Default::default();
                }
            }
        }
        self.selected = session_id.map(str::to_owned);
        let Some(session_id) = session_id else {
            return true;
        };
        let found = self.position(session_id);
        if let Some(index) = found {
            let entry = self.ordered.remove(index);
            self.ordered.push(entry);
        }
        found.is_some()
    }

    /// Mount the loading placeholder, evicting the oldest
    /// entry beyond the cap while never evicting the viewed child.
    pub fn prepare(&mut self, session_id: &str) {
        if let Some(index) = self.position(session_id) {
            let entry = self.ordered.remove(index);
            self.ordered.push(entry);
            return;
        }
        self.ordered
            .push((session_id.to_owned(), ChildTranscript::default()));
        while self.ordered.len() > MAX_CACHED_SUBAGENT_TRANSCRIPTS {
            let Some(index) = self
                .ordered
                .iter()
                .position(|(id, _)| Some(id) != self.selected.as_ref())
            else {
                break;
            };
            let (evicted, _) = self.ordered.remove(index);
            // The per-child maps stay bounded with the cache: an evicted
            // child re-derives its parent instruction from fetched history and
            // anchors at the newest content instead of a parked scroll offset.
            self.parent_instructions.remove(&evicted);
            self.scroll_offsets.remove(&Some(evicted));
        }
    }

    /// Tail-merge against the cached history,
    /// prepend the remembered parent instruction, rebuild the transcript.
    pub fn replace_history(
        &mut self,
        session_id: &str,
        latest: Vec<Value>,
        history_complete: bool,
        show_thinking: bool,
    ) -> bool {
        self.prepare(session_id);
        self.remember_parent_instruction_from_history(session_id, &latest);
        let (cached_history, cached_complete) = {
            let transcript = self.child_mut(session_id).expect("prepare cached the id");
            (transcript.history.clone(), transcript.history_complete)
        };
        let rendered = if history_complete || cached_history.is_none() || !cached_complete {
            latest.clone()
        } else {
            merge_history_tail(cached_history.as_deref().unwrap_or(&[]), &latest)
        };
        // The child transcript starts with the parent's spawn task, a
        // synthesized `parent-instruction:<child>` entry.
        let rendered = match self.parent_instructions.get(session_id) {
            Some(instruction)
                if !rendered
                    .iter()
                    .any(|entry| entry_id(entry) == entry_id(instruction)) =>
            {
                let mut prepended = vec![instruction.clone()];
                prepended.extend(rendered);
                prepended
            }
            _ => rendered,
        };
        self.rebuild(session_id, rendered, history_complete, show_thinking)
    }

    fn rebuild(
        &mut self,
        session_id: &str,
        rendered: Vec<Value>,
        history_complete: bool,
        show_thinking: bool,
    ) -> bool {
        let Some(transcript) = self.child_mut(session_id) else {
            return false;
        };
        let previous = transcript.history.clone();
        transcript.history_complete = history_complete || transcript.history_complete;
        if previous.is_some() && previous.as_deref() == Some(rendered.as_slice()) {
            transcript.fetch_state = None;
            return false;
        }
        transcript.fetch_state = None;
        // Rebuild in place: a fresh `Transcript::default()` restarts the
        // revision stream while the child's render cache survives, so a
        // same-length rebuild would reuse stale heights and layouts.
        transcript.transcript.clear();
        for entry in &rendered {
            transcript.transcript.add(&json!({"entry": entry}));
        }
        transcript.transcript.set_show_reasoning(show_thinking);
        for (index, (message, severity)) in transcript.local_user_messages.iter().enumerate() {
            let id = local_message_id(session_id, index);
            local::add_message(
                &mut transcript.transcript,
                &id,
                severity_role(*severity),
                message,
            );
        }
        transcript.history = Some(rendered);
        true
    }

    /// Once per active period, append the
    /// ready message when a child leaves running/blocked for idle, or its
    /// error when it leaves for failed. A new active period retires the parked
    /// row first, so at most one shows and only while the child stays put.
    pub fn announce_transition(&mut self, session: &PublicChildSession) -> bool {
        if is_active(session.status) {
            if self.active_session_ids.insert(session.id.clone()) {
                self.remove_parked_message(&session.id);
            }
            return false;
        }
        let (message, severity) = match session.status {
            SessionStatus::Idle => (READY_MESSAGE.to_owned(), Severity::Info),
            SessionStatus::Failed => (failed_message(session.failure.as_deref()), Severity::Error),
            _ => {
                self.active_session_ids.remove(&session.id);
                return false;
            }
        };
        if !self.active_session_ids.remove(&session.id) {
            return false;
        }
        self.append_local_user_message(&session.id, &message, severity);
        if let Some(transcript) = self.child_mut(&session.id) {
            transcript.parked_row = transcript.local_user_messages.len().checked_sub(1);
        }
        true
    }

    /// Drop the parked ready or failed row: its period ended when the child
    /// started work on a new instruction (one shows at a time).
    /// Local ids are positional, so every later row re-renders under a fresh
    /// one; reusing the vacated id would overwrite a live row on the next append.
    fn remove_parked_message(&mut self, session_id: &str) {
        let Some(transcript) = self.child_mut(session_id) else {
            return;
        };
        let Some(index) = transcript.parked_row.take() else {
            return;
        };
        for i in index..transcript.local_user_messages.len() {
            transcript
                .transcript
                .remove(&local_message_id(session_id, i));
        }
        transcript.local_user_messages.remove(index);
        for (i, (message, severity)) in transcript
            .local_user_messages
            .iter()
            .enumerate()
            .skip(index)
        {
            let id = local_message_id(session_id, i);
            local::add_message(
                &mut transcript.transcript,
                &id,
                severity_role(*severity),
                message,
            );
        }
    }

    /// A client-owned row the server never sees.
    pub fn append_local_user_message(
        &mut self,
        session_id: &str,
        content: &str,
        severity: Severity,
    ) {
        self.prepare(session_id);
        let Some(transcript) = self.child_mut(session_id) else {
            return;
        };
        let index = transcript.local_user_messages.len();
        transcript
            .local_user_messages
            .push((content.to_owned(), severity));
        let id = local_message_id(session_id, index);
        local::add_message(
            &mut transcript.transcript,
            &id,
            severity_role(severity),
            content,
        );
    }

    /// Replace the loading placeholder unless history exists.
    pub fn show_error(&mut self, session_id: &str) {
        self.prepare(session_id);
        let Some(transcript) = self.child_mut(session_id) else {
            return;
        };
        if transcript.history.is_none() {
            transcript.fetch_state = Some(FetchState::Error);
        }
    }

    /// Remember a parent instruction from live events: first one wins.
    pub fn remember_instruction(&mut self, instruction: Value) {
        let Some(session_id) = instruction.get("sessionId").and_then(Value::as_str) else {
            return;
        };
        self.parent_instructions
            .entry(session_id.to_owned())
            .or_insert(instruction);
    }

    /// Remember the parent instruction from fetched history: latest wins.
    fn remember_parent_instruction_from_history(&mut self, session_id: &str, history: &[Value]) {
        let Some(instruction) = history.iter().find(|entry| {
            entry.get("type").and_then(Value::as_str) == Some("message")
                && entry.get("role").and_then(Value::as_str) == Some("user")
                && entry.get("source").and_then(Value::as_str) == Some("turn_start")
        }) else {
            return;
        };
        self.parent_instructions
            .insert(session_id.to_owned(), instruction.clone());
    }

    /// Drop every cached transcript when the subagent views reset.
    pub fn clear(&mut self) {
        self.ordered.clear();
        self.selected = None;
        self.parent_instructions.clear();
        self.active_session_ids.clear();
        self.scroll_offsets.clear();
    }

    fn position(&self, session_id: &str) -> Option<usize> {
        self.ordered.iter().position(|(id, _)| id == session_id)
    }
}

/// Keep the cached prefix up to the first shared
/// id, then append the new tail.
pub fn merge_history_tail(history: &[Value], latest: &[Value]) -> Vec<Value> {
    if latest.is_empty() {
        return Vec::new();
    }
    let indices: HashMap<&str, usize> = history
        .iter()
        .enumerate()
        .filter_map(|(index, entry)| entry_id(entry).map(|id| (id, index)))
        .collect();
    let overlap = latest
        .iter()
        .filter_map(|entry| entry_id(entry).and_then(|id| indices.get(id)).copied())
        .next()
        .unwrap_or(history.len());
    let mut merged = history[..overlap].to_vec();
    merged.extend(latest.iter().cloned());
    merged
}

pub(super) fn entry_id(entry: &Value) -> Option<&str> {
    entry.get("id").and_then(Value::as_str)
}

pub(super) fn local_message_id(session_id: &str, index: usize) -> String {
    format!("subagent-local-{session_id}-{index}")
}

/// Local severity rows: the role carries the
/// severity so the transcript renderer styles the border and the text.
fn severity_role(severity: Severity) -> &'static str {
    match severity {
        Severity::Info => "subagent_info",
        Severity::Error => "subagent_error",
    }
}
