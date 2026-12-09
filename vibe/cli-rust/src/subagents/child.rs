//! One cached child transcript and its view strings.

use std::time::Duration;

use serde_json::Value;

use crate::transcript::Transcript;
use crate::utils::clean::clean_output;
use crate::utils::text::bounded_message;

pub const MAX_CACHED_SUBAGENT_TRANSCRIPTS: usize = 5;
/// Messages the first backward history read fetches for a child transcript.
pub const HISTORY_RESUME_TAIL_MESSAGES: u64 = 20;
pub const HISTORY_PAGE_LIMIT: u64 = 500;
/// Transcript refreshes drain on a 50 ms debounce.
pub const REFRESH_DEBOUNCE: Duration = Duration::from_millis(50);

pub const LOADING_PLACEHOLDER: &str = "Loading subagent transcript…";
pub const EMPTY_PLACEHOLDER: &str = "No transcript yet.";
pub const ERROR_PLACEHOLDER: &str =
    "This subagent is closed. Its transcript is no longer available.";
pub const READ_ONLY_MESSAGE: &str = "You can't interact with a subagent directly. Return to Main conversation and ask the main agent to stop it.";
pub const READY_MESSAGE: &str = "This subagent is ready for a new instruction. Return to Main conversation and ask the main agent to give it a new goal or stop it.";

/// The failed child's row: its history never records the failed Turn, so the error shows here.
pub fn failed_message(error: Option<&str>) -> String {
    let error = error.map(|error| clean_output(&bounded_message(error.trim())));
    let head = match error
        .as_deref()
        .map(str::trim)
        .filter(|error| !error.is_empty())
    {
        Some(error) => format!("This subagent failed: {error}"),
        None => "This subagent failed.".to_owned(),
    };
    format!("{head}\nIt keeps its work so far. Return to Main conversation and ask the main agent to resume it.")
}

/// Severity of locally appended child-transcript messages.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Severity {
    Info,
    Error,
}

/// Placeholder shown before the first history lands, or after a failed fetch.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum FetchState {
    Loading,
    Error,
}

/// Fetch answers, applied on the main thread.
pub enum Event {
    Fetched {
        session_id: String,
        history: Vec<Value>,
        complete: bool,
    },
    Failed {
        session_id: String,
    },
}

/// One cached child transcript.
pub struct ChildTranscript {
    pub transcript: Transcript,
    /// The child's height and layout cache, keyed by its own revisions; swapped in by `swap_with`.
    pub transcript_cache: crate::utils::transcript_cache::TranscriptCache,
    /// Prepared rows, dropped when the view leaves the child.
    pub markdown_cache: crate::ui::markdown::MarkdownCache,
    /// Document height of the last overflowing child frame (`View::last_total`).
    pub last_total: u16,
    pub history: Option<Vec<Value>>,
    pub history_complete: bool,
    pub local_user_messages: Vec<(String, Severity)>,
    /// Index in `local_user_messages` of the ready or failed row, retired when the child works again.
    pub parked_row: Option<usize>,
    pub fetch_state: Option<FetchState>,
}

impl Default for ChildTranscript {
    fn default() -> Self {
        Self {
            transcript: Transcript::default(),
            transcript_cache: crate::utils::transcript_cache::TranscriptCache::default(),
            markdown_cache: crate::ui::markdown::MarkdownCache::default(),
            last_total: 0,
            history: None,
            history_complete: false,
            local_user_messages: Vec::new(),
            parked_row: None,
            fetch_state: Some(FetchState::Loading),
        }
    }
}

impl ChildTranscript {
    /// Exchange the transcript and everything keyed by its revisions with the view's, around a child frame.
    pub fn swap_with(&mut self, view: &mut crate::app::View) {
        std::mem::swap(&mut view.transcript, &mut self.transcript);
        std::mem::swap(&mut view.transcript_cache, &mut self.transcript_cache);
        std::mem::swap(&mut view.markdown_cache, &mut self.markdown_cache);
        std::mem::swap(&mut view.last_total, &mut self.last_total);
    }

    /// The placeholder row the empty child view shows, if any.
    pub fn placeholder(&self) -> Option<&'static str> {
        self.placeholder_with(self.transcript.is_empty())
    }

    /// Same, with the empty check supplied by the caller: during a frame the
    /// child's transcript is swapped into `View`, so `self.transcript` holds
    /// the main conversation and cannot answer it.
    pub fn placeholder_with(&self, rendered_is_empty: bool) -> Option<&'static str> {
        match self.fetch_state {
            Some(FetchState::Loading) => Some(LOADING_PLACEHOLDER),
            Some(FetchState::Error) if self.history.is_none() => Some(ERROR_PLACEHOLDER),
            _ if rendered_is_empty => Some(EMPTY_PLACEHOLDER),
            _ => None,
        }
    }
}
