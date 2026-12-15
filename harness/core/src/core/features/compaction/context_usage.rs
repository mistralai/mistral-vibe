//! How full the agent model's context is with a reply, for the hooks that read
//! the reply.
//!
//! The size is the one the provider reported for the reply, against the window
//! and threshold the compaction check compares with. What fills the context is
//! split by each category's share of the request's measured bytes, as the
//! compaction check estimates a request from its bytes too.

use super::context::compaction_summary_index;
use super::request_size::reported_context_tokens;
use crate::core::error::CoreError;
use crate::core::features::skills;
use crate::core::hooks::{ContextCategoryId, HookContextCategory, HookContextUsage};
use crate::core::model_input_budget::{model_input_message_bytes, serialized_bytes};
use crate::core::state::HarnessState;
use crate::core::wire::completion::CompletionCandidate;
use crate::core::wire::message::{Message, StoredMessage};

/// The categories in the order a hook reads them.
const ORDER: [ContextCategoryId; 6] = [
    ContextCategoryId::System,
    ContextCategoryId::Tools,
    ContextCategoryId::Skills,
    ContextCategoryId::ToolResults,
    ContextCategoryId::CompactionSummary,
    ContextCategoryId::Conversation,
];

/// The usage `candidate` reports, for a hook that reads it before the reply
/// joins `state`'s context: the size the Session's context reads once it
/// joins. The output counts as conversation.
///
/// It fails where the compaction check would: on a context Core cannot
/// serialize.
pub(crate) fn reply_context_usage(
    state: &HarnessState,
    candidate: &CompletionCandidate,
) -> Result<HookContextUsage, CoreError> {
    let usage = candidate.usage.as_ref();
    let tokens = usage.and_then(reported_context_tokens);
    let output_tokens = usage.map_or(0, |usage| usage.output_tokens);
    let context = &state.config().settings.context;
    let categories = match tokens {
        Some(tokens) => categories(state, tokens, output_tokens)?,
        None => Vec::new(),
    };
    Ok(HookContextUsage {
        tokens,
        context_window: context.model_facts.context_window,
        compaction_threshold: context.compaction_threshold(),
        categories,
    })
}

/// `tokens` split across the categories: the output whole to the conversation,
/// the input by each category's share of the request's bytes.
fn categories(
    state: &HarnessState,
    tokens: u64,
    output_tokens: u64,
) -> Result<Vec<HookContextCategory>, CoreError> {
    let mut bytes = [0u64; ORDER.len()];
    let tools = state.resolved_tools().top_level_tools();
    // No tools are no tool definitions, not the bytes of an empty list.
    if !tools.is_empty() {
        bytes[index(ContextCategoryId::Tools)] = serialized_bytes(tools, "tool definitions")?;
    }
    let settings = &state.config().settings;
    let image_delivery = settings.context.effective_image_delivery().agent.mode;
    let image_cost = settings.context.model_facts.image_cost;
    // `skill` names a caller's own tool while skills are disabled.
    let skills_on = !settings.tools.skills.is_disabled();
    let messages = state.context.messages();
    let summary = compaction_summary_index(messages);
    for (place, message) in messages.iter().enumerate() {
        let size = model_input_message_bytes(message, image_delivery, image_cost)?;
        let id = if summary == Some(place) {
            ContextCategoryId::CompactionSummary
        } else {
            category(message, skills_on)
        };
        let slot = &mut bytes[index(id)];
        *slot = slot.saturating_add(size);
    }
    let input_tokens = tokens.saturating_sub(output_tokens);
    let mut shares = split(input_tokens, &bytes);
    let conversation = &mut shares[index(ContextCategoryId::Conversation)];
    *conversation = conversation.saturating_add(tokens - input_tokens);
    Ok(ORDER
        .iter()
        .zip(shares)
        .filter(|(_, tokens)| *tokens > 0)
        .map(|(&id, tokens)| HookContextCategory { id, tokens })
        .collect())
}

/// The category of `stored`, other than the compaction summary.
fn category(stored: &StoredMessage, skills_on: bool) -> ContextCategoryId {
    // A note on the instructions is a context message, but standing instructions, as
    // the system prompt is.
    if stored.instructions.is_some() {
        return ContextCategoryId::System;
    }
    match &stored.message {
        Message::System { .. } => ContextCategoryId::System,
        Message::Tool { name, .. } if skills_on && skills::is_direct_name(name) => {
            ContextCategoryId::Skills
        }
        Message::Tool { .. } => ContextCategoryId::ToolResults,
        Message::User { .. } | Message::Assistant { .. } => ContextCategoryId::Conversation,
    }
}

/// `id`'s place in `ORDER`.
const fn index(id: ContextCategoryId) -> usize {
    match id {
        ContextCategoryId::System => 0,
        ContextCategoryId::Tools => 1,
        ContextCategoryId::Skills => 2,
        ContextCategoryId::ToolResults => 3,
        ContextCategoryId::CompactionSummary => 4,
        ContextCategoryId::Conversation => 5,
    }
}

// `index` and `ORDER` agree, checked when Core compiles.
const _: () = {
    let mut place = 0;
    while place < ORDER.len() {
        assert!(index(ORDER[place]) == place);
        place += 1;
    }
};

/// Splits `total` in proportion to `weights` with the largest remainder
/// method, so the parts sum to `total` exactly. With no weight at all, the
/// whole goes to the conversation.
fn split(total: u64, weights: &[u64; ORDER.len()]) -> [u64; ORDER.len()] {
    let mut parts = [0u64; ORDER.len()];
    let sum: u128 = weights.iter().map(|&weight| u128::from(weight)).sum();
    if sum == 0 {
        parts[index(ContextCategoryId::Conversation)] = total;
        return parts;
    }
    let mut remainders = [(0u128, 0usize); ORDER.len()];
    let mut assigned = 0u64;
    for (slot, &weight) in weights.iter().enumerate() {
        let exact = u128::from(total) * u128::from(weight);
        // The quotient is at most `total`, so it fits.
        parts[slot] = u64::try_from(exact / sum).unwrap_or(u64::MAX);
        assigned = assigned.saturating_add(parts[slot]);
        remainders[slot] = (exact % sum, slot);
    }
    // Largest remainder first; ties go to the earlier category.
    remainders.sort_by(|left, right| right.0.cmp(&left.0).then(left.1.cmp(&right.1)));
    for (_, slot) in remainders
        .into_iter()
        .take(usize::try_from(total - assigned).unwrap_or(0))
    {
        parts[slot] += 1;
    }
    parts
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_gives_every_token_out_in_proportion() {
        assert_eq!(split(10, &[1, 1, 1, 0, 0, 0]), [4, 3, 3, 0, 0, 0]);
        assert_eq!(
            split(1_000, &[250, 0, 0, 0, 0, 750]),
            [250, 0, 0, 0, 0, 750]
        );
        assert_eq!(split(7, &[0, 0, 0, 0, 0, 0]), [0, 0, 0, 0, 0, 7]);
        assert_eq!(split(0, &[5, 5, 0, 0, 0, 0]), [0; 6]);
    }

    #[test]
    fn split_never_overflows_on_large_weights() {
        let parts = split(u64::MAX, &[u64::MAX, u64::MAX, 0, 0, 0, 1]);
        assert_eq!(
            parts.iter().map(|&part| u128::from(part)).sum::<u128>(),
            u128::from(u64::MAX)
        );
    }
}
