use serde::{Deserialize, Serialize};

use crate::core::error::CoreError;
use crate::core::model_input_budget::estimate_model_input_tokens;
use crate::core::older_images::OlderImages;
use crate::core::step_protocol::ToolDefinition;
use crate::core::wire::completion::TokenUsage;
use crate::core::wire::content::ContentBlock;
use crate::core::wire::message::{
    AssistantPart, Message, StoredMessage, ToolOutcome, UnknownFields, tool_calls_from_parts,
};

use super::standalone::{standalone_estimate, standalone_messages};
use super::{
    CompactionBudget, Prompts, fit_latest_user_message_to_budget, is_truncated_user_message,
    latest_preserved_user_index, prompt_message, validate_prompt,
};

/// The shape of one compaction model request, as the Runtime sees it.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum CompactionRequestKind {
    /// The agent's fitted history and tool catalog followed by the compaction
    /// prompt, sharing its prefix with the agent request.
    #[default]
    InContext,
    /// A dedicated summarizer prompt and a plain-text transcript of the same
    /// fitted history. The Runtime sends it without tools or reasoning.
    Standalone,
}

impl CompactionRequestKind {
    pub(crate) fn is_in_context(&self) -> bool {
        *self == Self::InContext
    }
}

/// How many times a cut-off summary is asked for again before Core keeps
/// what it has.
pub(crate) const SUMMARY_CUT_OFF_RETRIES: u32 = 1;

/// Which summary request a compaction has out. A checkpoint records it while
/// the request is out.
///
/// ```text
/// (no reply yet) ----------------------------+
///                                            v
/// InContext --failed or minimal--> Standalone --failed--> Failed
///     |                                 |
///     +------------cut off--------------+--> CutOffRetry --cut off or failed--> Truncate
///                                                                                  (Failed without a partial)
/// ```
///
/// A refusal as too long refits the request within the same phase. A
/// complete summary from any phase goes on to replace the history. Truncate
/// keeps the longest cut-off text, cut at a line end to the room and noted,
/// in place of a summary.
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum CompactionPhase {
    /// The last accepted agent request, its reply, a placeholder result per
    /// tool call of the reply, then the compaction prompt. The provider can
    /// serve its prefix from the cache of the agent request.
    InContext,
    /// The summarizer prompt and a text transcript of the same history.
    Standalone,
    /// The standalone request again after a cut-off summary, with the
    /// instruction to answer briefly. `partial` is the longest cut-off text
    /// so far; an empty one is `None`.
    CutOffRetry {
        attempt: u32,
        partial: Option<PartialSummary>,
        /// Keys the cut-off retry object carries beyond its attempt and partial.
        unknown: UnknownFields,
    },
}

/// The text of a cut-off summary and the usage of the call that wrote it, so
/// the compaction that keeps the text counts that call.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct PartialSummary {
    pub(crate) text: String,
    // Boxed: a pending compaction carries its phase, and most phases have no partial.
    usage: Option<Box<TokenUsage>>,
}

impl PartialSummary {
    /// `None` when `text` is empty or only whitespace.
    pub(crate) fn new(text: Option<String>, usage: Option<TokenUsage>) -> Option<Self> {
        text.filter(|text| !text.trim().is_empty())
            .map(|text| Self {
                text,
                usage: usage.map(Box::new),
            })
    }

    pub(crate) fn usage(&self) -> Option<&TokenUsage> {
        self.usage.as_deref()
    }

    pub(crate) fn into_usage(self) -> Option<TokenUsage> {
        self.usage.map(|usage| *usage)
    }
}

impl CompactionPhase {
    pub(crate) fn request_kind(&self) -> CompactionRequestKind {
        match self {
            Self::InContext => CompactionRequestKind::InContext,
            Self::Standalone | Self::CutOffRetry { .. } => CompactionRequestKind::Standalone,
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct CompactionProjection {
    /// What the summary covers: the history up to and including the last
    /// reply, a placeholder result per tool call of the reply, then the
    /// compaction prompt. Without a reply, the whole history and the prompt.
    /// Every phase's request derives from it, so it is the only message list
    /// a checkpoint records.
    messages: Vec<StoredMessage>,
    /// The number of summary requests sent before this one in this compaction.
    attempt: u32,
    phase: CompactionPhase,
    /// After a refusal as too long in this compaction, the estimate every
    /// later request stays under. See [`after_refusal`](Self::after_refusal).
    refit_limit: Option<u64>,
    /// The messages this attempt sends.
    request: Vec<StoredMessage>,
    /// Canonical conversation indexes for a legacy checkpoint whose fitted request was saved as
    /// the projection messages. None keeps the usual positional copy alignment. This is derived
    /// at restore, never serialized, and stays stable as images are replaced.
    conversation_indices: Option<Box<[Option<usize>]>>,
    /// Keys the projection object carries beyond the fields above.
    unknown: UnknownFields,
}

pub(crate) enum CompactionProjectionFit {
    Fitted(CompactionProjection),
    /// Not even the smallest standalone request fits the budget.
    TooLarge,
}

/// The result of replacing chosen older images in a compaction projection.
pub(crate) enum CompactionImageOmission {
    /// The projection holds none of the selected images.
    Unchanged,
    /// The projection holds selected images, but its request cannot be refitted.
    TooLarge,
    /// The refitted projection and how many images it replaced.
    Refitted {
        projection: CompactionProjection,
        omitted: usize,
    },
}

impl CompactionProjection {
    /// The first summary request of a compaction: in context when the history
    /// has a reply, else standalone.
    pub(crate) fn initial(
        canonical_messages: &[StoredMessage],
        generated_system: StoredMessage,
        extra_instructions: &str,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<CompactionProjectionFit, CoreError> {
        let messages = summary_scope(
            canonical_messages,
            generated_system,
            extra_instructions,
            prompts,
        );
        validate_projection(&messages)?;
        let phase = if reply_index(&messages).is_some() {
            CompactionPhase::InContext
        } else {
            CompactionPhase::Standalone
        };
        Self::fit(messages, 0, phase, None, tools, budget, prompts)
    }

    /// Validates a projection a checkpoint recorded and fits the request its
    /// phase sends.
    pub(crate) fn restore(
        messages: Vec<StoredMessage>,
        attempt: u32,
        phase: CompactionPhase,
        refit_limit: Option<u64>,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<CompactionProjectionFit, CoreError> {
        validate_projection(&messages)?;
        validate_phase(&phase, attempt)?;
        Self::fit(
            messages,
            attempt,
            phase,
            refit_limit,
            tools,
            budget,
            prompts,
        )
    }

    /// Finds the stable canonical coverage of a legacy projection that saved its removal-fitted
    /// request as `messages`. A current checkpoint already has positional coverage and keeps the
    /// usual copy path. A legacy request must instead align every conversational message, in
    /// order and with its source, to one unambiguous canonical message. The sole exception is the
    /// latest sent user message, which the old fitting code could verifiably truncate. Generated
    /// system and compaction prompt messages are projection-owned. None retains the conservative
    /// positional behavior when coverage is normal or cannot be established unambiguously.
    pub(crate) fn restored_conversation_indices(
        messages: &[StoredMessage],
        conversation: &[StoredMessage],
    ) -> Option<Vec<Option<usize>>> {
        if has_positional_coverage(messages, conversation) {
            return None;
        }
        legacy_conversation_indices(messages, conversation)
    }

    /// Keeps the canonical alignment derived when a legacy checkpoint was restored.
    pub(crate) fn with_conversation_indices(
        mut self,
        conversation_indices: Option<Box<[Option<usize>]>>,
    ) -> Self {
        self.conversation_indices = conversation_indices;
        self
    }

    /// What the summary covers, ending with the compaction prompt.
    pub(crate) fn messages(&self) -> &[StoredMessage] {
        &self.messages
    }

    /// This projection with the images `older` chose on `conversation` replaced by notes, for
    /// a Runtime whose saved state is over its host's size limit; its request refitted. What
    /// the summary covers is a copy of the conversation's start, so it keeps the images the
    /// conversation keeps (see [`OlderImages::apply_to_copy`]). Distinguishes a projection with
    /// no selected images from one whose refitted request no longer fits, so the caller can
    /// leave both it and the conversation unchanged in the latter case.
    pub(crate) fn without_older_images(
        &self,
        older: &OlderImages,
        conversation: &[StoredMessage],
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<CompactionImageOmission, CoreError> {
        let mut messages = self.messages.clone();
        let omitted = match &self.conversation_indices {
            Some(indices) => older.apply_to_aligned_copy(&mut messages, indices),
            None => older.apply_to_copy(conversation, &mut messages),
        };
        if omitted == 0 {
            return Ok(CompactionImageOmission::Unchanged);
        }
        Ok(
            match Self::fit(
                messages,
                self.attempt,
                self.phase.clone(),
                self.refit_limit,
                tools,
                budget,
                prompts,
            )? {
                CompactionProjectionFit::Fitted(projection) => CompactionImageOmission::Refitted {
                    projection: projection
                        .with_unknown(self.unknown.clone())
                        .with_conversation_indices(self.conversation_indices.clone()),
                    omitted,
                },
                CompactionProjectionFit::TooLarge => CompactionImageOmission::TooLarge,
            },
        )
    }

    /// The messages the Runtime sends for this attempt.
    pub(crate) fn model_messages(&self) -> &[StoredMessage] {
        &self.request
    }

    pub(crate) fn attempt(&self) -> u32 {
        self.attempt
    }

    /// Keys the projection object carried beyond its own fields.
    pub(crate) fn unknown(&self) -> &UnknownFields {
        &self.unknown
    }

    /// Sets the keys the projection object carried in the checkpoint it restores from.
    pub(crate) fn with_unknown(mut self, unknown: UnknownFields) -> Self {
        self.unknown = unknown;
        self
    }

    pub(crate) fn phase(&self) -> &CompactionPhase {
        &self.phase
    }

    pub(crate) fn refit_limit(&self) -> Option<u64> {
        self.refit_limit
    }

    pub(crate) fn request_kind(&self) -> CompactionRequestKind {
        self.phase.request_kind()
    }

    /// The uncorrected estimate of this attempt's request, as the Runtime
    /// sends it: with the tool catalog in context, without it standalone.
    pub(crate) fn request_estimate(
        &self,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
    ) -> Result<u64, CoreError> {
        estimate_request(&self.request, &self.phase, tools, budget)
    }

    /// The request that follows a failed attempt: Standalone after
    /// InContext. Returns `None` when nothing follows and the compaction
    /// fails.
    pub(crate) fn after_failure(
        &self,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<Option<Self>, CoreError> {
        match self.phase {
            CompactionPhase::InContext => {
                self.next_attempt(CompactionPhase::Standalone, None, tools, budget, prompts)
            }
            CompactionPhase::Standalone | CompactionPhase::CutOffRetry { .. } => Ok(None),
        }
    }

    /// The request that follows a cut-off summary whose text so far is
    /// `partial`: a cut-off retry while retries are left, keeping the longer
    /// partial. Returns `None` when no retry is left: the compaction then
    /// keeps the longer partial (see [`Self::kept_partial`]).
    pub(crate) fn after_cut_off(
        &self,
        partial: Option<PartialSummary>,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<Option<Self>, CoreError> {
        let (attempt, partial) = match &self.phase {
            CompactionPhase::InContext | CompactionPhase::Standalone => (1, partial),
            CompactionPhase::CutOffRetry {
                attempt,
                partial: saved,
                ..
            } => {
                if *attempt >= SUMMARY_CUT_OFF_RETRIES {
                    return Ok(None);
                }
                (attempt + 1, longer(saved.clone(), partial))
            }
        };
        self.next_attempt(
            CompactionPhase::CutOffRetry {
                unknown: Default::default(),
                attempt,
                partial,
            },
            None,
            tools,
            budget,
            prompts,
        )
    }

    /// The cut-off text kept when nothing follows this attempt: the longer
    /// of the partial saved by a cut-off retry and `partial`, the text of
    /// this attempt's own cut-off response. `None` when both are empty.
    pub(crate) fn kept_partial(&self, partial: Option<PartialSummary>) -> Option<PartialSummary> {
        match &self.phase {
            CompactionPhase::CutOffRetry { partial: saved, .. } => longer(saved.clone(), partial),
            CompactionPhase::InContext | CompactionPhase::Standalone => partial,
        }
    }

    /// The request that follows a refusal as too long of this attempt's
    /// request: the same phase, refitted under both the budget, counted at
    /// the grown correction, and `refit_limit` (see
    /// [`EstimateCorrection::refit_limit`](super::overflow::EstimateCorrection::refit_limit)). The refit is therefore smaller by
    /// at least the correction's floor growth even when the budget is far
    /// above the refused request. An in-context request already at its minimal size
    /// goes to Standalone. Returns `None` when even the minimal request of
    /// the last phase does not fit.
    pub(crate) fn after_refusal(
        &self,
        refit_limit: u64,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<Option<Self>, CoreError> {
        let refit_limit = self
            .refit_limit
            .map_or(refit_limit, |saved| saved.min(refit_limit));
        self.next_attempt(
            self.phase.clone(),
            Some(refit_limit),
            tools,
            budget,
            prompts,
        )
    }

    fn next_attempt(
        &self,
        phase: CompactionPhase,
        refit_limit: Option<u64>,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<Option<Self>, CoreError> {
        let attempt = self
            .attempt
            .checked_add(1)
            .ok_or_else(|| CoreError::invariant("compaction request attempt sequence exhausted"))?;
        match Self::fit(
            self.messages.clone(),
            attempt,
            phase,
            refit_limit.or(self.refit_limit),
            tools,
            budget,
            prompts,
        )? {
            CompactionProjectionFit::Fitted(next) => Ok(Some(
                next.with_conversation_indices(self.conversation_indices.clone()),
            )),
            CompactionProjectionFit::TooLarge => Ok(None),
        }
    }

    /// Fits the request `phase` sends under the budget and below every
    /// refused estimate. An in-context request that does not fit even with
    /// the oldest history removed becomes a standalone one.
    fn fit(
        messages: Vec<StoredMessage>,
        attempt: u32,
        phase: CompactionPhase,
        refit_limit: Option<u64>,
        tools: &[ToolDefinition],
        budget: CompactionBudget,
        prompts: &Prompts,
    ) -> Result<CompactionProjectionFit, CoreError> {
        let limit = request_limit(budget.token_threshold, refit_limit);
        let mut phase = phase;
        if phase == CompactionPhase::InContext {
            if let Some(request) = fit_in_context(&messages, tools, budget, limit)? {
                return Ok(CompactionProjectionFit::Fitted(Self {
                    unknown: Default::default(),
                    messages,
                    attempt,
                    phase,
                    refit_limit,
                    request,
                    conversation_indices: None,
                }));
            }
            phase = CompactionPhase::Standalone;
        }
        let cut_off_instruction = match &phase {
            CompactionPhase::CutOffRetry { .. } => Some(prompts.cut_off_retry.as_str()),
            CompactionPhase::InContext | CompactionPhase::Standalone => None,
        };
        let Some(request) = standalone_messages(&messages, limit, cut_off_instruction)? else {
            return Ok(CompactionProjectionFit::TooLarge);
        };
        Ok(CompactionProjectionFit::Fitted(Self {
            unknown: Default::default(),
            messages,
            attempt,
            phase,
            refit_limit,
            request,
            conversation_indices: None,
        }))
    }
}

/// Whether a restored projection has the current summary scope's positional coverage. Generated
/// system content can be rebuilt under new settings, and the prompt and reply placeholders are
/// projection-owned, so none of those needs a canonical content match. Every other position,
/// including the reply's position and the presence of all earlier messages, must agree.
fn has_positional_coverage(messages: &[StoredMessage], conversation: &[StoredMessage]) -> bool {
    if messages.len() < 2
        || !messages[0].is_generated_system()
        || validate_prompt(messages).is_err()
    {
        return false;
    }
    let body = &messages[..messages.len() - 1];
    let positional = |projected: &[StoredMessage]| {
        projected.iter().enumerate().all(|(index, message)| {
            conversation.get(index).is_some_and(|original| {
                if message.is_generated_system() || original.is_generated_system() {
                    message.is_generated_system()
                        && original.is_generated_system()
                        && matches!(message.message, Message::System { .. })
                        && matches!(original.message, Message::System { .. })
                } else {
                    same_message_source_and_content(message, original)
                }
            })
        })
    };
    match (reply_index(body), reply_index(conversation)) {
        (Some(projected_reply), Some(canonical_reply)) if projected_reply == canonical_reply => {
            positional(&body[..=projected_reply])
                && valid_reply_placeholders(&body[projected_reply], &body[projected_reply + 1..])
        }
        (None, None) => {
            (conversation.is_empty() && body.len() == 1 && body[0].is_generated_system())
                || (body.len() == conversation.len() && positional(body))
        }
        _ => false,
    }
}

/// Reply placeholders are identified by their position, source and the reply's tool calls, not
/// by prompt text, which can change between the checkpoint and its restore.
fn valid_reply_placeholders(reply: &StoredMessage, placeholders: &[StoredMessage]) -> bool {
    let Message::Assistant { content, .. } = &reply.message else {
        return false;
    };
    let calls = tool_calls_from_parts(content);
    calls.len() == placeholders.len()
        && calls.iter().zip(placeholders).all(|(call, stored)| {
            stored.is_injected()
                && matches!(
                    &stored.message,
                    Message::Tool {
                        tool_call_id,
                        name,
                        outcome: ToolOutcome::Success,
                        content,
                        ..
                    } if tool_call_id == &call.id
                        && name == &call.name
                        && content.len() == 1
                        && matches!(
                            content[0].block(),
                            rmcp::model::ContentBlock::Text(_)
                        )
                )
        })
}

fn same_message_source_and_content(left: &StoredMessage, right: &StoredMessage) -> bool {
    left.source == right.source && left.message == right.message
}

/// Aligns the whole-history scope used by checkpoints written before the summary scope ended at
/// the last reply. Oldest-first removal leaves a subsequence. Matching from the newest message
/// back reflects that removal, but a repeated source-and-content match is rejected rather than
/// guessed: only one candidate may remain at each step. The old fitter's one latest-user text cut
/// is accepted only at that same structural position in both sequences.
fn legacy_conversation_indices(
    messages: &[StoredMessage],
    conversation: &[StoredMessage],
) -> Option<Vec<Option<usize>>> {
    if messages.len() < 2
        || !messages[0].is_generated_system()
        || validate_prompt(messages).is_err()
    {
        return None;
    }
    let projected_latest_user = latest_preserved_user_index(messages);
    let canonical_latest_user = latest_preserved_user_index(conversation);
    let mut indices = vec![None; messages.len()];
    let mut before = conversation.len();
    let mut truncated = false;
    for index in (1..messages.len() - 1).rev() {
        let message = &messages[index];
        let mut candidates = conversation[..before]
            .iter()
            .enumerate()
            .rev()
            .filter(|(_, original)| same_message_source_and_content(message, original));
        let exact = candidates.next().map(|(original, _)| original);
        if candidates.next().is_some() {
            return None;
        }
        let original = if let Some(original) = exact {
            original
        } else {
            if truncated || projected_latest_user != Some(index) || canonical_latest_user.is_none()
            {
                return None;
            }
            let canonical = canonical_latest_user.unwrap();
            if canonical >= before
                || !conversation[canonical].is_sent_user_message()
                || !message.is_sent_user_message()
                || !is_truncated_user_message(&message.message, &conversation[canonical].message)
            {
                return None;
            }
            truncated = true;
            canonical
        };
        indices[index] = Some(original);
        before = original;
    }
    Some(indices)
}

/// The history a summary covers: up to and including the last reply, then a
/// placeholder result per tool call of the reply, then the compaction prompt.
/// The prefix is the last agent request the provider accepted, byte for byte,
/// so the provider can serve it from its cache. The reply's real results and
/// anything newer go back after the summary when the history is rebuilt.
fn summary_scope(
    canonical_messages: &[StoredMessage],
    generated_system: StoredMessage,
    extra_instructions: &str,
    prompts: &Prompts,
) -> Vec<StoredMessage> {
    let mut messages = if canonical_messages.is_empty() {
        vec![generated_system]
    } else {
        canonical_messages.to_vec()
    };
    if let Some(reply) = messages
        .iter()
        .rposition(|stored| matches!(stored.message, Message::Assistant { .. }))
    {
        messages.truncate(reply + 1);
        let Message::Assistant { content, .. } = &messages[reply].message else {
            unreachable!("the reply is an assistant message");
        };
        let placeholders = tool_calls_from_parts(content)
            .into_iter()
            .map(|call| {
                StoredMessage::injected(Message::tool(
                    call.id,
                    call.name,
                    ToolOutcome::Success,
                    vec![ContentBlock::text(prompts.tool_result_placeholder.clone())],
                    None,
                ))
            })
            .collect::<Vec<_>>();
        messages.extend(placeholders);
    }
    messages.push(prompt_message(
        prompts.in_context.as_deref(),
        extra_instructions,
    ));
    messages
}

/// The position of the reply the summary scope ends with: the last assistant
/// message, followed only by its placeholders and the prompt.
fn reply_index(messages: &[StoredMessage]) -> Option<usize> {
    messages
        .iter()
        .rposition(|stored| matches!(stored.message, Message::Assistant { .. }))
}

/// The estimate a request must stay under: the budget, and the refit limit
/// after a refusal.
fn request_limit(token_threshold: Option<u64>, refit_limit: Option<u64>) -> Option<u64> {
    match (token_threshold, refit_limit) {
        (Some(threshold), Some(refit)) => Some(threshold.min(refit)),
        (threshold, None) => threshold,
        (None, refit) => refit,
    }
}

fn estimate_request(
    request: &[StoredMessage],
    phase: &CompactionPhase,
    tools: &[ToolDefinition],
    budget: CompactionBudget,
) -> Result<u64, CoreError> {
    match phase {
        CompactionPhase::InContext => {
            estimate_model_input_tokens(request, tools, budget.image_delivery, budget.image_cost)
        }
        CompactionPhase::Standalone | CompactionPhase::CutOffRetry { .. } => {
            standalone_estimate(request)
        }
    }
}

/// The in-context request under `limit`, with the fewest oldest history
/// items removed. The reply and its placeholders are never removed. `None`
/// when even the minimal request does not fit.
fn fit_in_context(
    messages: &[StoredMessage],
    tools: &[ToolDefinition],
    budget: CompactionBudget,
    limit: Option<u64>,
) -> Result<Option<Vec<StoredMessage>>, CoreError> {
    let Some(limit) = limit else {
        return Ok(Some(messages.to_vec()));
    };
    if estimate_model_input_tokens(messages, tools, budget.image_delivery, budget.image_cost)?
        < limit
    {
        return Ok(Some(messages.to_vec()));
    }
    fit_by_removal(messages, tools, budget, limit, reply_index(messages))
}

/// Removes the fewest oldest history items that bring the request under the
/// threshold, and else truncates the latest user message of the minimal
/// history. Never removes the assistant message at `exchange_start` or the tool
/// results after it.
fn fit_by_removal(
    messages: &[StoredMessage],
    tools: &[ToolDefinition],
    budget: CompactionBudget,
    token_threshold: u64,
    exchange_start: Option<usize>,
) -> Result<Option<Vec<StoredMessage>>, CoreError> {
    let removable_history_items = messages
        .len()
        .saturating_sub(2 + usize::from(latest_preserved_user_index(messages).is_some()));
    let mut lower = 1;
    let mut upper = removable_history_items;
    let mut fitted = None;
    while lower <= upper {
        let removed = lower + (upper - lower) / 2;
        let candidate = remove_oldest_history(messages, removed, exchange_start)?;
        if estimate_model_input_tokens(&candidate, tools, budget.image_delivery, budget.image_cost)?
            < token_threshold
        {
            fitted = Some(candidate);
            upper = removed.saturating_sub(1);
        } else {
            lower = removed + 1;
        }
    }
    if fitted.is_some() {
        return Ok(fitted);
    }
    let minimal = remove_oldest_history(messages, removable_history_items, exchange_start)?;
    fit_latest_user_message_to_budget(
        &minimal,
        tools,
        token_threshold,
        budget.image_delivery,
        budget.image_cost,
    )
}

/// Removes the oldest history items one by one. The newest tool exchange,
/// from `exchange_start` on, is kept by position: a provider can reuse a tool
/// call ID in a later turn, so a removed tool call takes with it only the
/// results of its own exchange.
fn remove_oldest_history(
    messages: &[StoredMessage],
    removal_count: usize,
    exchange_start: Option<usize>,
) -> Result<Vec<StoredMessage>, CoreError> {
    let (prompt, history) = messages
        .split_last()
        .ok_or_else(|| CoreError::invariant("compaction projection is empty"))?;
    let (older, newest) =
        history.split_at(exchange_start.unwrap_or(history.len()).min(history.len()));
    let mut older = older.to_vec();
    let mut newest = newest.to_vec();
    for _ in 0..removal_count {
        // No user message follows the newest exchange, so the latest user
        // message is among the older messages.
        let protected_user = latest_preserved_user_index(&older);
        if let Some(index) = (1..older.len()).find(|index| Some(*index) != protected_user) {
            let removed = older.remove(index);
            remove_rest_of_exchange(&mut older, index, &removed.message);
            continue;
        }
        let Some(index) = newest.iter().position(|stored| {
            !matches!(
                stored.message,
                Message::Assistant { .. } | Message::Tool { .. }
            )
        }) else {
            break;
        };
        newest.remove(index);
    }
    older.append(&mut newest);
    older.push(prompt.clone());
    Ok(older)
}

/// The longer of two partial summaries.
fn longer(
    saved: Option<PartialSummary>,
    partial: Option<PartialSummary>,
) -> Option<PartialSummary> {
    match (saved, partial) {
        (Some(saved), Some(partial)) if partial.text.len() > saved.text.len() => Some(partial),
        (Some(saved), _) => Some(saved),
        (None, partial) => partial,
    }
}

/// A cut-off retry follows at least one cut-off request and is within the
/// retries allowed. A refusal as too long refits within a phase, so the other
/// phases can be at any attempt.
fn validate_phase(phase: &CompactionPhase, attempt: u32) -> Result<(), CoreError> {
    let CompactionPhase::CutOffRetry { attempt: retry, .. } = phase else {
        return Ok(());
    };
    if attempt == 0 || !(1..=SUMMARY_CUT_OFF_RETRIES).contains(retry) {
        return Err(CoreError::invalid_command(format!(
            "compaction attempt {attempt} with cut-off retry {retry} is outside the range of \
             the cut-off retry phase"
        )));
    }
    Ok(())
}

fn validate_projection(messages: &[StoredMessage]) -> Result<(), CoreError> {
    validate_prompt(messages)?;
    let generated_systems = messages
        .iter()
        .enumerate()
        .filter(|(_, stored)| stored.is_generated_system())
        .collect::<Vec<_>>();
    if !matches!(
        generated_systems.as_slice(),
        [(0, stored)] if matches!(stored.message, Message::System { .. })
    ) {
        return Err(CoreError::invalid_command(
            "compaction projection must begin with one generated system message",
        ));
    }
    Ok(())
}

/// Removes the rest of the tool exchange that the message removed at `index`
/// belonged to. A provider can reuse a tool call ID in a later turn, so the
/// exchange is found by position: the assistant message precedes its results,
/// and a later assistant message that reuses an ID starts another exchange.
fn remove_rest_of_exchange(messages: &mut Vec<StoredMessage>, index: usize, removed: &Message) {
    match removed {
        Message::Assistant { content, .. } => {
            remove_tool_results_from(messages, index, tool_call_ids(content));
        }
        Message::Tool { tool_call_id, .. } => {
            let Some(assistant_index) = messages[..index].iter().rposition(|stored| {
                matches!(
                    &stored.message,
                    Message::Assistant { content , .. }
                        if tool_call_ids(content).contains(tool_call_id)
                )
            }) else {
                return;
            };
            let removed = messages.remove(assistant_index);
            let Message::Assistant { content, .. } = &removed.message else {
                return;
            };
            remove_tool_results_from(messages, assistant_index, tool_call_ids(content));
        }
        Message::System { .. } | Message::User { .. } => {}
    }
}

fn tool_call_ids(content: &[AssistantPart]) -> Vec<String> {
    tool_calls_from_parts(content)
        .into_iter()
        .map(|call| call.id)
        .collect()
}

/// Removes the results of `call_ids` from `start` on. An ID stops matching at
/// the next assistant message that reuses it.
fn remove_tool_results_from(
    messages: &mut Vec<StoredMessage>,
    start: usize,
    mut call_ids: Vec<String>,
) {
    let mut index = start;
    while index < messages.len() && !call_ids.is_empty() {
        match &messages[index].message {
            Message::Assistant { content, .. } => {
                let reused = tool_call_ids(content);
                call_ids.retain(|call_id| !reused.contains(call_id));
            }
            Message::Tool { tool_call_id, .. } if call_ids.contains(tool_call_id) => {
                messages.remove(index);
                continue;
            }
            _ => {}
        }
        index += 1;
    }
}

#[cfg(test)]
mod tests;
