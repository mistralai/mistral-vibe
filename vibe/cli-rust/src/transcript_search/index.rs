//! Pre-normalized transcript search index (built off-thread) with lazy preview snippets.

use std::sync::Arc;

use super::extract::extract_raw;
use super::normalize::{find_matches_in_normalized, normalize, normalize_query, Normalized};
use super::snippet::excerpt;
use crate::transcript::Transcript;
use crate::ui::markdown;

/// Minimum normalized characters required before incremental search runs.
pub const MIN_QUERY_CHARS: usize = 2;

/// Short label naming the kind of transcript entry a match came from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Source {
    User,
    Assistant,
    Tool,
    Thinking,
    Notice,
}

impl Source {
    pub fn label(self) -> &'static str {
        match self {
            Self::User => "you",
            Self::Assistant => "assistant",
            Self::Tool => "tool",
            Self::Thinking => "thinking",
            Self::Notice => "notice",
        }
    }
}

/// Lightweight match pointer; preview snippets are formatted lazily only for visible rows.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Hit {
    pub indexed_entry: usize,
    pub indexed_segment: usize,
    pub entry_id: Arc<str>,
    pub entry_index: usize,
    pub occurrence: usize,
    pub source: Source,
    pub orig_start: usize,
    pub orig_end: usize,
    pub in_body: bool,
}

/// Cheap UI-thread snapshot of one entry before off-thread Markdown stripping and Unicode normalization.
pub struct RawEntry {
    pub(super) entry_id: Arc<str>,
    pub(super) entry_index: usize,
    pub(super) source: Source,
    pub(super) segments: Vec<RawSegment>,
}

pub(super) struct RawSegment {
    pub(super) text: String,
    pub(super) strip_markdown: bool,
    pub(super) in_body: bool,
}

struct IndexedSegment {
    text: String,
    norm: Normalized,
    in_body: bool,
}

struct IndexedEntry {
    entry_id: Arc<str>,
    entry_index: usize,
    source: Source,
    segments: Vec<IndexedSegment>,
}

/// Cached, pre-normalized transcript index shared with background search tasks via `Arc`.
pub struct SearchIndex {
    pub revision: u64,
    pub raw: bool,
    entries: Vec<IndexedEntry>,
}

/// Normalized query ready for matching, or `None` when empty or shorter than `MIN_QUERY_CHARS`.
pub fn ready_needle(query: &str) -> Option<String> {
    let needle = normalize_query(query);
    (needle.chars().count() >= MIN_QUERY_CHARS).then_some(needle)
}

/// Quickly clone raw entry texts on the UI thread (no Markdown parsing or Unicode normalization).
pub fn snapshot(transcript: &Transcript, raw: bool) -> Vec<RawEntry> {
    transcript
        .lines()
        .filter_map(|entry| extract_raw(&entry, raw))
        .collect()
}

impl SearchIndex {
    /// Build a pre-normalized index off the UI thread from raw entry snapshots.
    pub fn build(raw_entries: Vec<RawEntry>, revision: u64, raw: bool) -> Self {
        let mut entries = Vec::with_capacity(raw_entries.len());
        for raw_entry in raw_entries {
            let mut segments = Vec::with_capacity(raw_entry.segments.len());
            for seg in raw_entry.segments {
                let text = match seg.strip_markdown {
                    true => markdown::plain(&seg.text),
                    false => seg.text,
                };
                if text.trim().is_empty() {
                    continue;
                }
                let norm = normalize(&text);
                segments.push(IndexedSegment {
                    text,
                    norm,
                    in_body: seg.in_body,
                });
            }
            if !segments.is_empty() {
                entries.push(IndexedEntry {
                    entry_id: raw_entry.entry_id,
                    entry_index: raw_entry.entry_index,
                    source: raw_entry.source,
                    segments,
                });
            }
        }
        Self {
            revision,
            raw,
            entries,
        }
    }

    /// Find every normalized-exact match of a pre-normalized `needle`, oldest first.
    pub fn query(&self, needle: &str) -> Vec<Hit> {
        if needle.is_empty() {
            return Vec::new();
        }
        let mut hits = Vec::new();
        for (indexed_entry, entry) in self.entries.iter().enumerate() {
            let mut occurrence = 0;
            for (indexed_segment, segment) in entry.segments.iter().enumerate() {
                for (orig_start, orig_end) in find_matches_in_normalized(&segment.norm, needle) {
                    hits.push(Hit {
                        indexed_entry,
                        indexed_segment,
                        entry_id: Arc::clone(&entry.entry_id),
                        entry_index: entry.entry_index,
                        occurrence,
                        source: entry.source,
                        orig_start,
                        orig_end,
                        in_body: segment.in_body,
                    });
                    occurrence += 1;
                }
            }
        }
        hits
    }

    /// Build the single-line preview snippet for one visible `hit`.
    pub fn snippet(&self, hit: &Hit) -> (String, usize, usize) {
        let Some(segment) = self
            .entries
            .get(hit.indexed_entry)
            .and_then(|entry| entry.segments.get(hit.indexed_segment))
        else {
            return (String::new(), 0, 0);
        };
        excerpt(&segment.text, hit.orig_start, hit.orig_end)
    }
}

/// Synchronous convenience wrapper building the index and querying it once (used in unit tests).
pub fn search(transcript: &Transcript, query: &str, raw: bool) -> (SearchIndex, Vec<Hit>) {
    let index = SearchIndex::build(snapshot(transcript, raw), transcript.revision(), raw);
    let hits = ready_needle(query)
        .map(|needle| index.query(&needle))
        .unwrap_or_default();
    (index, hits)
}
