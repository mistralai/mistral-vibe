use std::collections::BTreeSet;

use serde::de::IgnoredAny;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::core::features::compaction::{
    CompactionBudget, CompactionPhase, CompactionProjection, CompactionProjectionFit,
    CompactionTrigger, PartialSummary, PendingCompaction, Prompts as CompactionPrompts,
};
use crate::core::hooks::{HookContextMessage, HookContextUsage, HookPoint, hook_action_id};
use crate::core::model_context::{ModelContext, normalize_images};
use crate::core::state::{ActivePhase, ActiveTurn, TurnState};
use crate::core::step_protocol::ToolDefinition;
use crate::core::turn::{PendingLifecycleHook, TurnOutcome};
use crate::core::wire::completion::CompletionCandidate;
use crate::core::wire::completion::validate_token_usage;
use crate::core::wire::content::{ContentBlock, validate_non_empty_content};
use crate::core::wire::message::{StoredMessage, UnknownFields};
use crate::core::wire::user_message::{OutputType, TurnInputKind};

use super::context::CheckpointStoredMessage;
use super::program_calls::CheckpointProgramCalls;
use super::schema::{
    CheckpointCompletionCandidate, CheckpointContent, CheckpointProtocolError, CheckpointTokenUsage,
};
use super::tool::CheckpointToolBatch;
use super::validate_derived_hook_action_id;

/// What restoring a pending compaction needs from the restored session.
pub(super) struct CompactionRestore<'a> {
    pub generated_system: StoredMessage,
    pub conversation: &'a [StoredMessage],
    pub tools: &'a [ToolDefinition],
    pub budget: CompactionBudget,
    pub prompts: &'a CompactionPrompts,
}

/// Measures what a pending `post_llm_call` or `post_agent_turn` hook reads of the restored
/// context, which the checkpoint does not keep, from the hook's candidate.
pub(super) type MeasureReplyContext<'a> =
    &'a dyn Fn(&CompletionCandidate) -> Result<HookContextUsage, String>;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(transparent)]
pub(super) struct CheckpointTurnState(CheckpointTurnStateRepr);

#[allow(clippy::large_enum_variant)] // A short-lived serialization form; boxing would only add indirection.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
enum CheckpointTurnStateRepr {
    PostCompaction {
        pending: Box<CheckpointPostCompaction>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Idle {
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Compacting {
        compaction_id: String,
        trigger: CheckpointCompactionTrigger,
        projection: CheckpointCompactionProjection,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Active {
        turn_id: String,
        iterations: u32,
        phase: CheckpointActivePhase,
        /// Retained for V1 compatibility; new checkpoints always write Empty.
        queued: CheckpointQueuedTurn,
        /// Steering stored by earlier V1 captures; restore moves it into the
        /// pending input queue. Current captures keep steering in the
        /// checkpoint's `pending_input` and always write this field as an
        /// empty array, so Core versions that require the field can still read
        /// the checkpoint.
        #[serde(default)]
        pending_steer: Vec<CheckpointStoredMessage>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        pending_context: Vec<CheckpointStoredMessage>,
        model_input_ready: bool,
        #[serde(default, skip_serializing_if = "is_zero")]
        output_limit_retries: u32,
        /// Absent when the Turn has none, as in checkpoints written before it existed.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        output_type: Option<CheckpointOutputType>,
        /// Finds the Turn's input when the model context does not record it.
        #[serde(default, skip_serializing_if = "is_zero")]
        delivered_steering: u32,
        #[serde(default, skip_serializing_if = "is_false")]
        input_reduced: bool,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        program_calls: Vec<CheckpointProgramCalls>,
        /// Omitted when empty. A checkpoint written before the field existed restores it empty,
        /// so the Turn's next search prints the guidance again.
        #[serde(default, skip_serializing_if = "BTreeSet::is_empty")]
        connector_guidance_shown: BTreeSet<String>,
        /// Keys the Active object carries beyond the fields above.
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Terminal {
        turn_id: String,
        outcome: CheckpointTurnOutcome,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointTurnState {
    pub(super) fn capture(turn: &TurnState) -> Result<Self, String> {
        match turn {
            TurnState::Idle { unknown } => Ok(Self(CheckpointTurnStateRepr::Idle {
                unknown: unknown.clone(),
            })),
            TurnState::PostCompaction(pending) => {
                Ok(Self(CheckpointTurnStateRepr::PostCompaction {
                    pending: Box::new(CheckpointPostCompaction::capture(pending)),
                    unknown: pending.state_unknown.clone(),
                }))
            }
            TurnState::Compacting { pending, unknown } => {
                let trigger = pending.between_turns_trigger().ok_or_else(|| {
                    "between-turn compaction contains an in-turn continuation".to_string()
                })?;
                validate_identity(pending.compaction_id(), "compaction ID")?;
                Ok(Self(CheckpointTurnStateRepr::Compacting {
                    compaction_id: pending.compaction_id().to_string(),
                    trigger: CheckpointCompactionTrigger::capture(trigger),
                    projection: CheckpointCompactionProjection::capture(pending.projection())?,
                    unknown: unknown.clone(),
                }))
            }
            TurnState::Active(active) => {
                validate_identity(&active.turn_id, "active checkpoint turn ID")?;
                Ok(Self(CheckpointTurnStateRepr::Active {
                    turn_id: active.turn_id.clone(),
                    iterations: active.iterations,
                    phase: CheckpointActivePhase::capture(
                        &active.phase,
                        &active.turn_id,
                        active.iterations,
                    )?,
                    queued: CheckpointQueuedTurn::Empty {
                        unknown: active.queued_unknown.clone(),
                    },
                    pending_steer: Vec::new(),
                    pending_context: capture_pending_context(&active.pending_context)?,
                    model_input_ready: active.model_input_ready,
                    output_limit_retries: active.output_limit_retries,
                    output_type: active.output_type.as_ref().map(|output_type| {
                        CheckpointOutputType::capture(output_type, &active.output_type_unknown)
                    }),
                    delivered_steering: active.delivered_steering,
                    input_reduced: active.input_reduced,
                    program_calls: active
                        .program_calls
                        .iter()
                        .map(CheckpointProgramCalls::capture)
                        .collect(),
                    connector_guidance_shown: active.connector_guidance_shown.clone(),
                    unknown: active.unknown.clone(),
                }))
            }
            TurnState::Terminal {
                turn_id,
                outcome,
                unknown,
            } => {
                validate_identity(turn_id, "terminal checkpoint turn ID")?;
                Ok(Self(CheckpointTurnStateRepr::Terminal {
                    turn_id: turn_id.clone(),
                    outcome: CheckpointTurnOutcome::capture(outcome),
                    unknown: unknown.clone(),
                }))
            }
        }
    }

    /// Removes steering stored by an earlier V1 capture so restore can move it
    /// into the pending input queue.
    pub(super) fn take_legacy_steering(&mut self) -> Vec<CheckpointStoredMessage> {
        match &mut self.0 {
            CheckpointTurnStateRepr::Active { pending_steer, .. } => std::mem::take(pending_steer),
            _ => Vec::new(),
        }
    }

    pub(super) fn restore(
        self,
        context: &ModelContext,
        compaction: CompactionRestore<'_>,
        measure_reply: MeasureReplyContext<'_>,
    ) -> Result<TurnState, String> {
        match self.0 {
            CheckpointTurnStateRepr::PostCompaction { pending, unknown } => Ok(
                TurnState::PostCompaction(Box::new(pending.restore(unknown)?)),
            ),
            CheckpointTurnStateRepr::Idle { unknown } => Ok(TurnState::Idle { unknown }),
            CheckpointTurnStateRepr::Compacting {
                compaction_id,
                trigger,
                projection,
                unknown,
            } => {
                validate_identity(&compaction_id, "compaction ID")?;
                Ok(TurnState::Compacting {
                    pending: PendingCompaction::between_turns(
                        compaction_id,
                        trigger.restore(),
                        projection.restore(compaction)?,
                    ),
                    unknown,
                })
            }
            CheckpointTurnStateRepr::Active {
                turn_id,
                iterations,
                phase,
                queued,
                pending_steer: _,
                pending_context,
                model_input_ready,
                output_limit_retries,
                output_type,
                delivered_steering,
                input_reduced,
                program_calls,
                connector_guidance_shown,
                unknown,
            } => {
                let queued_unknown = match queued {
                    CheckpointQueuedTurn::Empty { unknown } => unknown,
                    CheckpointQueuedTurn::Pending { .. } => {
                        return Err("checkpoint contains pending queued requests; resume with the previous build before upgrading".to_string());
                    }
                };

                if turn_id.trim().is_empty() {
                    return Err("active checkpoint turn ID must not be empty".to_string());
                }
                let phase =
                    phase.restore(&turn_id, iterations, context, compaction, measure_reply)?;
                let (output_type, output_type_unknown) = match output_type {
                    Some(output_type) => {
                        let (output_type, unknown) = output_type.restore();
                        (Some(output_type), unknown)
                    }
                    None => (None, UnknownFields::new()),
                };
                Ok(TurnState::Active(ActiveTurn {
                    turn_id,
                    iterations,
                    phase,
                    pending_context: restore_pending_context(pending_context)?,
                    model_input_ready,
                    output_limit_retries,
                    // Not saved: a restored turn starts the count again.
                    text_tool_call_retries: 0,
                    output_type,
                    output_type_unknown,
                    delivered_steering,
                    input_reduced,
                    program_calls: program_calls
                        .into_iter()
                        .map(CheckpointProgramCalls::restore)
                        .collect(),
                    connector_guidance_shown,
                    unknown,
                    queued_unknown,
                }))
            }
            CheckpointTurnStateRepr::Terminal {
                turn_id,
                outcome,
                unknown,
            } => {
                validate_identity(&turn_id, "terminal checkpoint turn ID")?;
                Ok(TurnState::Terminal {
                    turn_id,
                    outcome: outcome.restore()?,
                    unknown,
                })
            }
        }
    }
}

/// The JSON Schema a Turn's answer must match, as saved. Its own keys stay on the object
/// (ADR 0044), so a newer build's field survives a restore.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(super) struct CheckpointOutputType {
    name: String,
    schema: Value,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointOutputType {
    fn capture(output_type: &OutputType, unknown: &UnknownFields) -> Self {
        Self {
            name: output_type.name.clone(),
            schema: output_type.schema.clone(),
            unknown: unknown.clone(),
        }
    }

    fn restore(self) -> (OutputType, UnknownFields) {
        (
            OutputType {
                name: self.name,
                schema: self.schema,
            },
            self.unknown,
        )
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
struct CheckpointCompactionProjection {
    attempt: u32,
    /// Absent for the in-context phase. Checkpoints captured before the
    /// phases existed name it `request`.
    #[serde(
        default,
        alias = "request",
        skip_serializing_if = "CheckpointCompactionPhase::is_in_context"
    )]
    phase: CheckpointCompactionPhase,
    /// Present only in the cut-off retry phase.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    cut_off_retry: Option<CheckpointCutOffRetry>,
    /// After a refusal as too long in this compaction, the estimate every
    /// later summary request stays under.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    refit_limit: Option<u64>,
    /// What the summary covers, without the generated system message. A
    /// checkpoint written before the summary scope ended at the last reply
    /// holds the fitted request instead, which restores the same way.
    messages: Vec<CheckpointStoredMessage>,
    /// Keys the projection object carries beyond the fields above.
    #[serde(flatten)]
    unknown: UnknownFields,
}

#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq)]
enum CheckpointCompactionPhase {
    #[default]
    #[serde(rename = "in_context")]
    InContext,
    #[serde(rename = "standalone")]
    Standalone,
    #[serde(rename = "cut_off_retry")]
    CutOffRetry,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
struct CheckpointCutOffRetry {
    attempt: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    partial: Option<String>,
    /// The usage of the call that wrote `partial`. Absent without a partial,
    /// when that call reported none, and in checkpoints captured before Core
    /// counted it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    partial_usage: Option<CheckpointTokenUsage>,
    /// Keys the cut-off retry object carries beyond the fields above.
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointCompactionPhase {
    fn is_in_context(&self) -> bool {
        *self == Self::InContext
    }
}

fn capture_phase(
    phase: &CompactionPhase,
) -> (CheckpointCompactionPhase, Option<CheckpointCutOffRetry>) {
    match phase {
        CompactionPhase::InContext => (CheckpointCompactionPhase::InContext, None),
        CompactionPhase::Standalone => (CheckpointCompactionPhase::Standalone, None),
        CompactionPhase::CutOffRetry {
            attempt,
            partial,
            unknown,
        } => (
            CheckpointCompactionPhase::CutOffRetry,
            Some(CheckpointCutOffRetry {
                attempt: *attempt,
                unknown: unknown.clone(),
                partial: partial.as_ref().map(|partial| partial.text.clone()),
                partial_usage: partial
                    .as_ref()
                    .and_then(PartialSummary::usage)
                    .map(CheckpointTokenUsage::capture),
            }),
        ),
    }
}

fn restore_phase(
    phase: CheckpointCompactionPhase,
    cut_off_retry: Option<CheckpointCutOffRetry>,
) -> Result<CompactionPhase, String> {
    match (phase, cut_off_retry) {
        (CheckpointCompactionPhase::InContext, None) => Ok(CompactionPhase::InContext),
        (CheckpointCompactionPhase::Standalone, None) => Ok(CompactionPhase::Standalone),
        (CheckpointCompactionPhase::CutOffRetry, Some(retry)) => {
            if retry
                .partial
                .as_ref()
                .is_some_and(|partial| partial.trim().is_empty())
            {
                return Err("cut-off retry partial summary must not be empty".to_string());
            }
            if retry.partial.is_none() && retry.partial_usage.is_some() {
                return Err("cut-off retry usage needs its partial summary".to_string());
            }
            let usage = retry.partial_usage.map(CheckpointTokenUsage::restore);
            validate_token_usage(usage.as_ref()).map_err(str::to_string)?;
            Ok(CompactionPhase::CutOffRetry {
                attempt: retry.attempt,
                partial: PartialSummary::new(retry.partial, usage),
                unknown: retry.unknown,
            })
        }
        (CheckpointCompactionPhase::CutOffRetry, None) => {
            Err("cut-off retry phase is missing its attempt".to_string())
        }
        (_, Some(_)) => Err("only the cut-off retry phase records a cut-off retry".to_string()),
    }
}

impl CheckpointCompactionProjection {
    fn capture(projection: &CompactionProjection) -> Result<Self, String> {
        let messages = projection
            .messages()
            .iter()
            .filter(|message| !message.is_generated_system())
            .map(CheckpointStoredMessage::capture)
            .collect::<Result<Vec<_>, _>>()?;
        let (phase, cut_off_retry) = capture_phase(projection.phase());
        Ok(Self {
            attempt: projection.attempt(),
            phase,
            cut_off_retry,
            refit_limit: projection.refit_limit(),
            messages,
            unknown: projection.unknown().clone(),
        })
    }

    fn restore(self, compaction: CompactionRestore<'_>) -> Result<CompactionProjection, String> {
        let unknown = self.unknown;
        let phase = restore_phase(self.phase, self.cut_off_retry)?;
        let mut messages = vec![compaction.generated_system];
        messages.extend(
            self.messages
                .into_iter()
                .map(CheckpointStoredMessage::restore)
                .collect::<Result<Vec<_>, _>>()?,
        );
        // A compaction saved before images were normalized on entry still
        // holds its images at their original size.
        for message in &mut messages {
            normalize_images(message);
        }
        let conversation_indices =
            CompactionProjection::restored_conversation_indices(&messages, compaction.conversation);
        match CompactionProjection::restore(
            messages,
            self.attempt,
            phase,
            self.refit_limit,
            compaction.tools,
            compaction.budget,
            compaction.prompts,
        )
        .map_err(|error| error.detail().to_string())?
        {
            CompactionProjectionFit::Fitted(projection) => {
                Ok(projection.with_unknown(unknown).with_conversation_indices(
                    conversation_indices.map(|indices| indices.into_boxed_slice()),
                ))
            }
            CompactionProjectionFit::TooLarge => {
                Err("token threshold cannot fit the smallest compaction request".to_string())
            }
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
struct CheckpointPostCompaction {
    input: CheckpointPostCompactionInput,
    bindings: Vec<String>,
    usage: Option<CheckpointTokenUsage>,
    summary_action_id: String,
    #[serde(flatten)]
    unknown: UnknownFields,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
struct CheckpointPostCompactionInput {
    compaction_id: String,
    trigger: CheckpointCompactionTrigger,
    attempt: u32,
    summary: String,
    tokens_before: u64,
    tokens_after: u64,
    compaction_threshold: Option<u64>,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointPostCompaction {
    fn capture(hook: &crate::core::hooks::PendingPostCompaction) -> Self {
        let input = &hook.input;
        Self {
            input: CheckpointPostCompactionInput {
                compaction_id: input.compaction_id.clone(),
                trigger: CheckpointCompactionTrigger::capture(input.trigger),
                attempt: input.attempt,
                summary: input.summary.clone(),
                tokens_before: input.tokens_before,
                tokens_after: input.tokens_after,
                compaction_threshold: input.compaction_threshold,
                unknown: hook.input_unknown.clone(),
            },
            bindings: hook.bindings.clone(),
            usage: hook.usage.as_ref().map(CheckpointTokenUsage::capture),
            summary_action_id: hook.summary_action_id.clone(),
            unknown: hook.unknown.clone(),
        }
    }

    /// `state_unknown` holds the fields of the turn state that carries this hook.
    fn restore(
        self,
        state_unknown: UnknownFields,
    ) -> Result<crate::core::hooks::PendingPostCompaction, String> {
        let input = self.input;
        validate_identity(&input.compaction_id, "compaction ID")?;
        validate_identity(&self.summary_action_id, "summary action ID")?;
        if input.attempt == 0 || input.summary.is_empty() {
            return Err("invalid post-compaction attempt or summary".to_string());
        }
        Ok(crate::core::hooks::PendingPostCompaction {
            input: crate::core::hooks::PostCompactionInput {
                compaction_id: input.compaction_id,
                trigger: input.trigger.restore(),
                attempt: input.attempt,
                summary: input.summary,
                tokens_before: input.tokens_before,
                tokens_after: input.tokens_after,
                compaction_threshold: input.compaction_threshold,
            },
            bindings: self.bindings,
            usage: self.usage.map(CheckpointTokenUsage::restore),
            summary_action_id: self.summary_action_id,
            unknown: self.unknown,
            input_unknown: input.unknown,
            state_unknown,
        })
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
enum CheckpointCompactionTrigger {
    #[serde(rename = "manual")]
    Manual,
    #[serde(rename = "automatic")]
    Automatic,
}

impl CheckpointCompactionTrigger {
    fn capture(trigger: CompactionTrigger) -> Self {
        match trigger {
            CompactionTrigger::Manual => Self::Manual,
            CompactionTrigger::Automatic => Self::Automatic,
        }
    }

    fn restore(self) -> CompactionTrigger {
        match self {
            Self::Manual => CompactionTrigger::Manual,
            Self::Automatic => CompactionTrigger::Automatic,
        }
    }
}

#[allow(clippy::enum_variant_names)]
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
enum CheckpointActivePhase {
    PostCompaction {
        pending: Box<CheckpointPostCompaction>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    AwaitingCompletion {
        action_id: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    AwaitingCompaction {
        compaction_id: String,
        projection: CheckpointCompactionProjection,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    AwaitingToolBatch {
        batch: CheckpointToolBatch,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    AwaitingHook {
        pending: CheckpointPendingLifecycleHook,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointActivePhase {
    fn capture(phase: &ActivePhase, turn_id: &str, iterations: u32) -> Result<Self, String> {
        match phase {
            ActivePhase::AwaitingCompletion { action_id, unknown } => {
                Ok(Self::AwaitingCompletion {
                    action_id: action_id.clone(),
                    unknown: unknown.clone(),
                })
            }
            ActivePhase::PostCompaction(pending) => Ok(Self::PostCompaction {
                pending: Box::new(CheckpointPostCompaction::capture(pending)),
                unknown: pending.state_unknown.clone(),
            }),
            ActivePhase::AwaitingCompaction { pending, unknown } => {
                let Some((pending_turn_id, pending_iterations)) = pending.in_turn_identity() else {
                    return Err(
                        "active compaction contains a between-turn continuation".to_string()
                    );
                };
                if pending_turn_id != turn_id || pending_iterations != iterations {
                    return Err(
                        "active compaction continuation does not match its active turn".to_string(),
                    );
                }
                validate_identity(pending.compaction_id(), "compaction ID")?;
                Ok(Self::AwaitingCompaction {
                    compaction_id: pending.compaction_id().to_string(),
                    projection: CheckpointCompactionProjection::capture(pending.projection())?,
                    unknown: unknown.clone(),
                })
            }
            ActivePhase::AwaitingToolBatch { batch, unknown } => Ok(Self::AwaitingToolBatch {
                batch: CheckpointToolBatch::capture(batch)?,
                unknown: unknown.clone(),
            }),
            ActivePhase::AwaitingHook { pending, unknown } => Ok(Self::AwaitingHook {
                pending: CheckpointPendingLifecycleHook::capture(pending, turn_id)?,
                unknown: unknown.clone(),
            }),
        }
    }

    fn restore(
        self,
        turn_id: &str,
        iterations: u32,
        context: &ModelContext,
        compaction: CompactionRestore<'_>,
        measure_reply: MeasureReplyContext<'_>,
    ) -> Result<ActivePhase, String> {
        match self {
            Self::AwaitingCompletion { action_id, unknown } => {
                Ok(ActivePhase::AwaitingCompletion { action_id, unknown })
            }
            Self::PostCompaction { pending, unknown } => Ok(ActivePhase::PostCompaction(Box::new(
                pending.restore(unknown)?,
            ))),
            Self::AwaitingCompaction {
                compaction_id,
                projection,
                unknown,
            } => Ok(ActivePhase::AwaitingCompaction {
                pending: PendingCompaction::in_turn(
                    compaction_id,
                    turn_id.to_string(),
                    iterations,
                    projection.restore(compaction)?,
                ),
                unknown,
            }),
            Self::AwaitingToolBatch { batch, unknown } => Ok(ActivePhase::AwaitingToolBatch {
                batch: batch.restore(super::tool_batch_calls_from_context(context)?)?,
                unknown,
            }),
            Self::AwaitingHook { pending, unknown } => Ok(ActivePhase::AwaitingHook {
                pending: pending.restore(turn_id, measure_reply)?,
                unknown,
            }),
        }
    }
}

fn capture_pending_context(
    messages: &[StoredMessage],
) -> Result<Vec<CheckpointStoredMessage>, String> {
    messages
        .iter()
        .map(|message| {
            CheckpointStoredMessage::capture_injected_context(message, "pending context")
        })
        .collect()
}

fn restore_pending_context(
    messages: Vec<CheckpointStoredMessage>,
) -> Result<Vec<StoredMessage>, String> {
    messages
        .into_iter()
        .map(|message| message.restore_injected_context("pending context"))
        .collect()
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
enum CheckpointQueuedTurn {
    Empty {
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    /// Decoded so restore can explain how to recover these requests.
    Pending {
        turn_id: String,
        messages: Vec<CheckpointStoredMessage>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
enum CheckpointTurnOutcome {
    Completed {
        output: CheckpointContent,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Rejected {
        reason: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Failed {
        error: CheckpointProtocolError,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Interrupted {
        reason: Option<String>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointTurnOutcome {
    fn capture(outcome: &TurnOutcome) -> Self {
        match outcome {
            TurnOutcome::Completed { output, unknown } => Self::Completed {
                output: CheckpointContent::capture(output),
                unknown: unknown.clone(),
            },
            TurnOutcome::Rejected { reason, unknown } => Self::Rejected {
                reason: reason.clone(),
                unknown: unknown.clone(),
            },
            TurnOutcome::Failed {
                error,
                unknown,
                error_unknown,
            } => Self::Failed {
                error: CheckpointProtocolError::capture(error, error_unknown),
                unknown: unknown.clone(),
            },
            TurnOutcome::Interrupted { reason, unknown } => Self::Interrupted {
                reason: reason.clone(),
                unknown: unknown.clone(),
            },
        }
    }

    fn restore(self) -> Result<TurnOutcome, String> {
        Ok(match self {
            Self::Completed { output, unknown } => TurnOutcome::Completed {
                output: output.restore_assistant("completed turn output")?,
                unknown,
            },
            Self::Rejected { reason, unknown } => TurnOutcome::Rejected { reason, unknown },
            Self::Failed { error, unknown } => {
                let (error, error_unknown) = error.restore();
                TurnOutcome::Failed {
                    error,
                    unknown,
                    error_unknown,
                }
            }
            Self::Interrupted { reason, unknown } => TurnOutcome::Interrupted { reason, unknown },
        })
    }
}

#[allow(clippy::large_enum_variant)]
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "hook", rename_all = "snake_case")]
enum CheckpointPendingLifecycleHook {
    PreAgentTurn {
        hook_binding_ids: Vec<String>,
        user_content: CheckpointContent,
        /// Absent for a user's message, and in checkpoints captured before context could
        /// start a Turn.
        #[serde(default, skip_serializing_if = "TurnInputKind::is_user")]
        input_kind: TurnInputKind,
        /// A context Turn's own context; absent when empty.
        #[serde(default, skip_serializing_if = "CheckpointContent::is_empty")]
        context_input: CheckpointContent,
        /// The context waiting for the Turn when it started, which the hook reads; absent
        /// when empty, and in checkpoints captured before the hook read it.
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        context_messages: Vec<CheckpointHookContextMessage>,
        /// Deprecated: still written by `mistralai-vibe-harness` 0.1.9. Accepted
        /// so those checkpoints restore; the value is ignored and never written.
        #[serde(default, skip_serializing)]
        previous_turn: IgnoredAny,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    PreLlmCall {
        hook_binding_ids: Vec<String>,
        completion_action_id: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    PostLlmCall {
        hook_binding_ids: Vec<String>,
        completion_action_id: String,
        candidate: CheckpointCompletionCandidate,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    PostAgentTurn {
        hook_binding_ids: Vec<String>,
        completion_action_id: String,
        candidate: CheckpointCompletionCandidate,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointPendingLifecycleHook {
    fn capture(pending: &PendingLifecycleHook, active_turn_id: &str) -> Result<Self, String> {
        match pending {
            PendingLifecycleHook::PreAgentTurn {
                action_id,
                hook_binding_ids,
                turn_id,
                user_content,
                input_kind,
                context_input,
                context_messages,
                unknown,
            } => {
                validate_pre_agent_content(user_content, *input_kind, context_input)?;
                if turn_id != active_turn_id {
                    return Err(format!(
                        "pre-agent hook turn ID {turn_id:?} does not match active turn ID {active_turn_id:?}"
                    ));
                }
                validate_derived_hook_action_id(
                    action_id,
                    active_turn_id,
                    HookPoint::PreAgentTurn,
                )?;
                Ok(Self::PreAgentTurn {
                    hook_binding_ids: hook_binding_ids.clone(),
                    user_content: CheckpointContent::capture(user_content),
                    input_kind: *input_kind,
                    context_input: CheckpointContent::capture(context_input),
                    context_messages: context_messages
                        .iter()
                        .map(CheckpointHookContextMessage::capture)
                        .collect(),
                    previous_turn: IgnoredAny,
                    unknown: unknown.clone(),
                })
            }
            PendingLifecycleHook::PreLlmCall {
                action_id,
                hook_binding_ids,
                completion_action_id,
                unknown,
            } => {
                validate_derived_hook_action_id(
                    action_id,
                    completion_action_id,
                    HookPoint::PreLlmCall,
                )?;
                Ok(Self::PreLlmCall {
                    hook_binding_ids: hook_binding_ids.clone(),
                    completion_action_id: completion_action_id.clone(),
                    unknown: unknown.clone(),
                })
            }
            PendingLifecycleHook::PostLlmCall {
                action_id,
                hook_binding_ids,
                completion_action_id,
                candidate,
                context: _,
                unknown,
            } => {
                validate_derived_hook_action_id(
                    action_id,
                    completion_action_id,
                    HookPoint::PostLlmCall,
                )?;
                Ok(Self::PostLlmCall {
                    hook_binding_ids: hook_binding_ids.clone(),
                    completion_action_id: completion_action_id.clone(),
                    candidate: CheckpointCompletionCandidate::capture(candidate)?,
                    unknown: unknown.clone(),
                })
            }
            PendingLifecycleHook::PostAgentTurn {
                action_id,
                hook_binding_ids,
                completion_action_id,
                candidate,
                context: _,
                unknown,
            } => {
                validate_derived_hook_action_id(
                    action_id,
                    completion_action_id,
                    HookPoint::PostAgentTurn,
                )?;
                Ok(Self::PostAgentTurn {
                    hook_binding_ids: hook_binding_ids.clone(),
                    completion_action_id: completion_action_id.clone(),
                    candidate: CheckpointCompletionCandidate::capture(candidate)?,
                    unknown: unknown.clone(),
                })
            }
        }
    }

    fn restore(
        self,
        active_turn_id: &str,
        measure_reply: MeasureReplyContext<'_>,
    ) -> Result<PendingLifecycleHook, String> {
        match self {
            Self::PreAgentTurn {
                hook_binding_ids,
                user_content,
                input_kind,
                context_input,
                context_messages,
                previous_turn: _,
                unknown,
            } => {
                let user_content = user_content.restore("pre-agent hook user content")?;
                let context_input = context_input.restore("pre-agent hook context input")?;
                let context_messages = context_messages
                    .into_iter()
                    .map(CheckpointHookContextMessage::restore)
                    .collect::<Result<_, _>>()?;
                validate_pre_agent_content(&user_content, input_kind, &context_input)?;
                Ok(PendingLifecycleHook::PreAgentTurn {
                    action_id: hook_action_id(active_turn_id, HookPoint::PreAgentTurn),
                    hook_binding_ids,
                    turn_id: active_turn_id.to_string(),
                    user_content,
                    input_kind,
                    context_input,
                    context_messages,
                    unknown,
                })
            }
            Self::PreLlmCall {
                hook_binding_ids,
                completion_action_id,
                unknown,
            } => Ok(PendingLifecycleHook::PreLlmCall {
                action_id: hook_action_id(&completion_action_id, HookPoint::PreLlmCall),
                hook_binding_ids,
                completion_action_id,
                unknown,
            }),
            Self::PostLlmCall {
                hook_binding_ids,
                completion_action_id,
                candidate,
                unknown,
            } => {
                let candidate = candidate.restore()?;
                Ok(PendingLifecycleHook::PostLlmCall {
                    action_id: hook_action_id(&completion_action_id, HookPoint::PostLlmCall),
                    hook_binding_ids,
                    completion_action_id,
                    context: measure_reply(&candidate)?,
                    candidate,
                    unknown,
                })
            }
            Self::PostAgentTurn {
                hook_binding_ids,
                completion_action_id,
                candidate,
                unknown,
            } => {
                let candidate = candidate.restore()?;
                Ok(PendingLifecycleHook::PostAgentTurn {
                    action_id: hook_action_id(&completion_action_id, HookPoint::PostAgentTurn),
                    hook_binding_ids,
                    completion_action_id,
                    context: measure_reply(&candidate)?,
                    candidate,
                    unknown,
                })
            }
        }
    }
}

/// One context message a pending `pre_agent_turn` hook reads.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
struct CheckpointHookContextMessage {
    content: CheckpointContent,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointHookContextMessage {
    fn capture(message: &HookContextMessage) -> Self {
        Self {
            content: CheckpointContent::capture(&message.content),
            unknown: message.unknown.clone(),
        }
    }

    fn restore(self) -> Result<HookContextMessage, String> {
        Ok(HookContextMessage {
            content: self
                .content
                .restore("pre-agent hook context message content")?,
            unknown: self.unknown,
        })
    }
}

fn validate_identity(id: &str, label: &str) -> Result<(), String> {
    if id.trim().is_empty() {
        return Err(format!("{label} must not be empty"));
    }
    Ok(())
}

fn is_false(value: &bool) -> bool {
    !value
}

fn is_zero(value: &u32) -> bool {
    *value == 0
}

/// A user's Turn has a message that is never empty, and no context input. A context Turn has
/// no user message; its context may be empty, when notifications are the Turn's input.
fn validate_pre_agent_content(
    user_content: &[ContentBlock],
    input_kind: TurnInputKind,
    context_input: &[ContentBlock],
) -> Result<(), String> {
    match input_kind {
        TurnInputKind::Context if user_content.is_empty() => Ok(()),
        TurnInputKind::Context => Err("a context turn's pre-agent hook has no user content".into()),
        TurnInputKind::User if !context_input.is_empty() => {
            Err("a user turn's pre-agent hook has no context input".into())
        }
        TurnInputKind::User => validate_non_empty_content(user_content, "pre-agent user content")
            .map_err(|error| error.detail().to_string()),
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn output_type_keeps_unknown_fields_and_writes_them_back() {
        let saved = json!({"name": "answer", "schema": {"type": "object"}, "newer": true});
        let loaded: CheckpointOutputType = serde_json::from_value(saved.clone()).unwrap();
        let (output_type, unknown) = loaded.restore();
        assert_eq!(output_type.name, "answer");
        assert_eq!(
            unknown,
            UnknownFields::from([("newer".to_string(), json!(true))])
        );
        let written =
            serde_json::to_value(CheckpointOutputType::capture(&output_type, &unknown)).unwrap();
        assert_eq!(written, saved);
    }
}
