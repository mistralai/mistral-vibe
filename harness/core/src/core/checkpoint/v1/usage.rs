//! The Session's and the Turn's token totals, as a checkpoint writes them.

use serde::{Deserialize, Serialize};

use crate::core::features::usage::{CommittedTokenUsage, TokenTotal};
use crate::core::wire::message::UnknownFields;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(super) struct CheckpointTokenUsage {
    input_tokens: u64,
    output_tokens: u64,
    cached_input_tokens: u64,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointTokenUsage {
    pub(super) fn capture(total: &TokenTotal) -> Self {
        Self {
            input_tokens: total.counts.input_tokens,
            output_tokens: total.counts.output_tokens,
            cached_input_tokens: total.counts.cached_input_tokens,
            unknown: total.unknown.clone(),
        }
    }

    pub(super) fn restore(self) -> TokenTotal {
        TokenTotal {
            counts: CommittedTokenUsage {
                input_tokens: self.input_tokens,
                output_tokens: self.output_tokens,
                cached_input_tokens: self.cached_input_tokens,
            },
            unknown: self.unknown,
        }
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn token_total_keeps_unknown_fields_and_writes_them_back() {
        let saved = json!({
            "input_tokens": 120,
            "output_tokens": 30,
            "cached_input_tokens": 80,
            "reasoning_tokens": 7
        });
        let usage: CheckpointTokenUsage = serde_json::from_value(saved.clone()).unwrap();

        let total = usage.restore();

        assert_eq!(
            total.counts,
            CommittedTokenUsage {
                input_tokens: 120,
                output_tokens: 30,
                cached_input_tokens: 80,
            }
        );
        assert_eq!(
            serde_json::to_value(CheckpointTokenUsage::capture(&total)).unwrap(),
            saved
        );
    }
}
