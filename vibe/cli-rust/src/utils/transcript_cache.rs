//! Cached transcript heights and cumulative positions for fast viewport lookup.

use crate::transcript::{Transcript, TurnDetails};

#[derive(Clone, Copy)]
pub struct EntryGeometry {
    pub height: u16,
    pub prewrapped: bool,
}

#[derive(Default)]
struct EntryHeights {
    rev: u64,
    geometry: Option<EntryGeometry>,
}

pub struct LayoutEntry {
    pub index: usize,
    pub top: u16,
    pub height: u16,
    pub prewrapped: bool,
}

#[derive(Default)]
pub struct TranscriptLayout {
    revision: u64,
    pub height: u16,
    pub entries: Vec<LayoutEntry>,
    /// Layout row of the first queued prompt, if any.
    pub queue_top: Option<u16>,
    /// Positions in `entries` of the settled user prompts, in order.
    pub prompts: Vec<usize>,
    /// Positions in `entries` of the messages steered into a turn, in order.
    pub steers: Vec<usize>,
    /// The `Worked for` groups laid out, in transcript order.
    pub details: Vec<TurnDetails>,
    /// Rows of the oldest entries left out to keep the rows within `u16`.
    pub trimmed: u32,
}

impl TranscriptLayout {
    /// The `Worked for` group the entry at `index` belongs to, as one of its steps.
    pub fn details_of(&self, index: usize) -> Option<&TurnDetails> {
        let at = self.details.partition_point(|details| details.last < index);
        self.details
            .get(at)
            .filter(|details| details.contains(index))
    }

    /// The blank rows that push the queued run down by `free` rows, to the viewport bottom.
    pub fn queue_spacer(&self, free: u16) -> QueueSpacer {
        self.queue_top
            .map_or_else(QueueSpacer::default, |at| QueueSpacer { at, height: free })
    }
}

/// Blank rows inserted at layout row `at`, above the queued run.
#[derive(Clone, Copy, Default)]
pub struct QueueSpacer {
    pub at: u16,
    pub height: u16,
}

impl QueueSpacer {
    /// Shift a layout row at or below the spacer past it.
    pub fn offset(self, top: u16) -> u16 {
        match top >= self.at {
            true => top.saturating_add(self.height),
            false => top,
        }
    }
}

#[derive(Default)]
pub struct TranscriptCache {
    history_from: Option<usize>,
    heights: Vec<EntryHeights>,
    layout: TranscriptLayout,
    width: u16,
    theme: usize,
    queue_paused: bool,
    raw: bool,
    /// The `collapse_turn_details` state the layout was built for: whether a turn was running then.
    details: Option<bool>,
}

impl TranscriptCache {
    /// Relayout when turns start or stop collapsing their details, or a turn starts or settles.
    pub fn ensure_details(&mut self, details: Option<bool>) {
        if self.details != details {
            self.details = details;
            self.invalidate_layout();
        }
    }

    pub fn start_history(&mut self, entries: usize) {
        self.history_from = Some(entries);
        self.invalidate_layout();
    }

    /// Keep cached heights on their shifted entries and prepare `count` prepended ones.
    pub fn start_older_history(&mut self, count: usize) {
        self.heights.splice(
            0..0,
            std::iter::repeat_with(EntryHeights::default).take(count),
        );
        self.start_history(count);
    }

    pub fn history_from(&self) -> usize {
        self.history_from.unwrap_or(0)
    }

    pub fn preparing_history(&self) -> bool {
        self.history_from.is_some()
    }

    /// Advance automatically each frame; no scroll input or additional RPC is needed.
    pub fn advance_history(&mut self, transcript: &Transcript) -> bool {
        let Some(end) = self.history_from else {
            return false;
        };
        if end == 0 {
            self.history_from = None;
            return false;
        }
        self.history_from = Some(transcript.history_batch_start(end));
        self.invalidate_layout();
        true
    }

    /// Drop cached geometry when width, theme, queue-header copy, or `/raw` changes.
    pub fn ensure_context(&mut self, width: u16, theme: usize, queue_paused: bool, raw: bool) {
        let context_changed = self.width != width
            || self.theme != theme
            || self.queue_paused != queue_paused
            || self.raw != raw;
        if context_changed {
            self.heights.clear();
            self.invalidate_layout();
            self.width = width;
            self.theme = theme;
            self.queue_paused = queue_paused;
            self.raw = raw;
        }
    }

    /// Cached height and wrapping mode for an ordered entry revision, at the context's width.
    pub fn geometry(
        &mut self,
        index: usize,
        rev: u64,
        compute: impl FnOnce() -> EntryGeometry,
    ) -> EntryGeometry {
        if self.heights.len() <= index {
            self.heights.resize_with(index + 1, EntryHeights::default);
        }
        let heights = &mut self.heights[index];
        if heights.rev != rev {
            heights.rev = rev;
            heights.geometry = None;
        }
        *heights.geometry.get_or_insert_with(compute)
    }

    /// The width the context lays entries out at.
    pub fn width(&self) -> u16 {
        self.width
    }

    pub fn layout(&self, revision: u64) -> Option<&TranscriptLayout> {
        (self.layout.revision == revision).then_some(&self.layout)
    }

    pub fn store_layout(
        &mut self,
        revision: u64,
        height: u16,
        entries: Vec<LayoutEntry>,
        queue_top: Option<u16>,
        prompts: Vec<usize>,
    ) -> &mut TranscriptLayout {
        self.layout = TranscriptLayout {
            revision,
            height,
            entries,
            queue_top,
            prompts,
            steers: Vec::new(),
            details: Vec::new(),
            trimmed: 0,
        };
        &mut self.layout
    }

    /// Rows the last layout left out above its oldest kept entry: older history could not show.
    pub fn trimmed(&self) -> u32 {
        self.layout.trimmed
    }

    pub fn invalidate_layout(&mut self) {
        self.layout.revision = 0;
    }
}
