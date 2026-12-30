//! The tokens a Session's committed model replies used.
//!
//! Core counts a reply when it joins the model context, and a compaction when
//! its summary replaces the context. A candidate Core discards (after a steer,
//! an interrupt or a hook retry) and a failed compaction are not counted, so
//! the total describes what the Session kept, not what the provider billed.
//!
//! Core keeps two totals: one for the Session, and one for the current or
//! latest Turn. A Turn's total starts empty when the Turn starts and counts
//! the replies and automatic compactions committed while it is active. A
//! compaction between Turns counts only in the Session total.

use serde::{Deserialize, Serialize};

use crate::core::state::HarnessState;
use crate::core::wire::completion::TokenUsage;
use crate::core::wire::message::UnknownFields;

/// Token counts summed over the Session's committed replies and compactions.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
pub(crate) struct CommittedTokenUsage {
    pub input_tokens: u64,
    pub output_tokens: u64,
    /// Input tokens read from the provider's cache; part of `input_tokens`.
    pub cached_input_tokens: u64,
}

impl CommittedTokenUsage {
    fn add(self, usage: &TokenUsage) -> Self {
        Self {
            input_tokens: self.input_tokens.saturating_add(usage.input_tokens),
            output_tokens: self.output_tokens.saturating_add(usage.output_tokens),
            cached_input_tokens: self
                .cached_input_tokens
                .saturating_add(usage.cached_input_tokens),
        }
    }
}

/// A running total owns its checkpoint fields. Only the counts cross the Step Protocol.
#[derive(Clone, Debug, Default, PartialEq)]
pub(crate) struct TokenTotal {
    pub(crate) counts: CommittedTokenUsage,
    pub(crate) unknown: UnknownFields,
}

impl From<CommittedTokenUsage> for TokenTotal {
    fn from(counts: CommittedTokenUsage) -> Self {
        Self {
            counts,
            unknown: UnknownFields::new(),
        }
    }
}

impl TokenTotal {
    fn record(&mut self, usage: &TokenUsage) {
        self.counts = self.counts.add(usage);
    }
}

/// Adds what the provider reported for a committed reply or a successful
/// compaction to the Session total, and to the Turn total while a Turn is
/// active. A call without usage leaves both totals unchanged.
pub(crate) fn record_committed_usage(state: &mut HarnessState, usage: Option<&TokenUsage>) {
    let Some(usage) = usage else {
        return;
    };
    state
        .committed_token_usage
        .get_or_insert_default()
        .record(usage);
    if state.active().is_some() {
        state.turn_token_usage.get_or_insert_default().record(usage);
    }
}

/// Empties the Turn total for a Turn that starts.
pub(crate) fn start_turn_usage(state: &mut HarnessState) {
    state.turn_token_usage = None;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn adding_usage_sums_each_count() {
        let usage = TokenUsage {
            unknown: Default::default(),
            input_tokens: 10,
            output_tokens: 4,
            total_tokens: 14,
            cached_input_tokens: 3,
            cache_write_tokens: 2,
            reasoning_tokens: 1,
        };

        let total = CommittedTokenUsage::default().add(&usage).add(&usage);

        assert_eq!(
            total,
            CommittedTokenUsage {
                input_tokens: 20,
                output_tokens: 8,
                cached_input_tokens: 6,
            }
        );
    }
}
