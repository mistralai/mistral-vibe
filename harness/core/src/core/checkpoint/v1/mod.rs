use std::collections::HashSet;

use serde::{Deserialize, Serialize};

use crate::core::config::{ContextSettings, HarnessConfig};
use crate::core::error::RestoreError;
use crate::core::features::compaction::{
    CompactionBudgets, EstimateCorrection, reply_context_usage,
};
use crate::core::features::instructions;
use crate::core::hooks::HookPoint;
use crate::core::hooks::hook_action_id;
use crate::core::model_context::ModelContext;
use crate::core::state::{ActivePhase, HarnessState, TurnState};
use crate::core::step_protocol::Action;
use crate::core::tools::execution::{ToolBatch, ToolExecution, ToolExecutionState};
use crate::core::turn::PendingLifecycleHook;
use crate::core::wire::completion::CompletionCandidate;
use crate::core::wire::message::tool_calls_from_parts;
use crate::core::wire::message::{Message, StoredMessageSource};
use crate::core::wire::tool::ToolCall;

use self::context::CheckpointContext;
use self::pending_input::{CheckpointNotifications, CheckpointPendingInput};
use self::turn::{CheckpointTurnState, CompactionRestore};

mod context;
mod pending_input;
mod program;
mod program_calls;
mod schema;
mod tool;
mod turn;
mod usage;

use usage::CheckpointTokenUsage;

pub(super) const CHECKPOINT_VERSION: u8 = 1;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(super) struct CheckpointV1 {
    #[serde(rename = "checkpoint_version")]
    _checkpoint_version: u8,
    context: CheckpointContext,
    compaction_count: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    last_reported_context_tokens: Option<u64>,
    /// Absent in checkpoints captured before the estimate correction existed,
    /// and while it is 1.
    #[serde(
        default = "no_estimate_correction",
        skip_serializing_if = "is_no_estimate_correction"
    )]
    estimate_correction: f64,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    rebuilt_since_reply: bool,
    /// Absent in checkpoints captured before Core counted committed usage,
    /// and until a committed call reports usage.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    committed_token_usage: Option<CheckpointTokenUsage>,
    /// Absent in checkpoints captured before Core counted a Turn's usage, and
    /// until the current or latest Turn reports usage.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    turn_token_usage: Option<CheckpointTokenUsage>,
    turn: CheckpointTurnState,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    last_finished_turn_id: Option<String>,
    #[serde(default, skip_serializing_if = "CheckpointPendingInput::is_empty")]
    pending_input: CheckpointPendingInput,
    #[serde(default)]
    notifications: CheckpointNotifications,
    /// Fields a newer build wrote on the checkpoint root, written back as they were (ADR 0044).
    #[serde(flatten)]
    unknown: crate::core::wire::message::UnknownFields,
}

impl CheckpointV1 {
    pub(super) fn capture(state: &HarnessState) -> Result<Self, String> {
        validate_restored_state(state)?;
        let (pending_input, notifications) = CheckpointPendingInput::capture(&state.pending_input)?;
        Ok(Self {
            _checkpoint_version: CHECKPOINT_VERSION,
            context: CheckpointContext::capture(
                &state.context,
                recorded_turn_input(state),
                recorded_waiting_context(state),
            )?,
            compaction_count: state.compaction_count,
            last_reported_context_tokens: state.last_reported_context_tokens,
            estimate_correction: state.estimate_correction.factor(),
            rebuilt_since_reply: state.rebuilt_since_reply,
            committed_token_usage: state
                .committed_token_usage
                .as_ref()
                .map(CheckpointTokenUsage::capture),
            turn_token_usage: state
                .turn_token_usage
                .as_ref()
                .map(CheckpointTokenUsage::capture),
            turn: CheckpointTurnState::capture(&state.turn)?,
            last_finished_turn_id: state.last_finished_turn_id.clone(),
            pending_input,
            notifications,
            unknown: state.unknown.clone(),
        })
    }

    /// Restores the checkpoint under `config`, moved there first from
    /// `moved_from` when given. The move comes before a pending compaction is
    /// fitted, since new model facts reset the estimate correction that fit
    /// uses.
    pub(super) fn restore(
        self,
        config: HarnessConfig,
        moved_from: Option<&ContextSettings>,
    ) -> Result<HarnessState, RestoreError> {
        let mut state = crate::core::initial_state(config)?;
        let restored_context = self.context.restore(
            state.config(),
            state.resolved_tools().tool_group_inventory_prompt_section(),
        )?;
        state.context = restored_context.context;
        let turn_input = restored_context.turn_input;
        let waiting_context = restored_context.waiting_context;
        state.compaction_count = self.compaction_count;
        state.last_reported_context_tokens = self.last_reported_context_tokens;
        state.estimate_correction = EstimateCorrection::restore(self.estimate_correction)?;
        state.rebuilt_since_reply = self.rebuilt_since_reply;
        state.committed_token_usage = self
            .committed_token_usage
            .map(CheckpointTokenUsage::restore);
        state.turn_token_usage = self.turn_token_usage.map(CheckpointTokenUsage::restore);
        if let Some(previous) = moved_from {
            crate::core::move_from_settings(&mut state, previous)?;
        }
        let generated_system = state.generated_system_message();
        let mut turn = self.turn;
        let legacy_steering = turn.take_legacy_steering();
        // The restored context, before the reply joins it, as when the hook was planned:
        // the same configuration gives the numbers the dispatched Action carries.
        let measure_reply = |candidate: &CompletionCandidate| {
            reply_context_usage(&state, candidate).map_err(|error| error.detail().to_string())
        };
        state.turn = turn.restore(
            &state.context,
            CompactionRestore {
                generated_system,
                conversation: state.context.messages(),
                tools: state.resolved_tools().top_level_tools(),
                budget: CompactionBudgets::from_settings(
                    &state.config().settings.context,
                    state.estimate_correction,
                )
                .request,
                prompts: &state.config().settings.prompts.compaction,
            },
            &measure_reply,
        )?;
        let turn_input = turn_input.unwrap_or_else(|| legacy_turn_input(&state));
        state.context.restore_turn_input(turn_input)?;
        let waiting_context = waiting_context.unwrap_or_else(|| legacy_waiting_context(&state));
        state.context.restore_waiting_context(waiting_context)?;
        state.last_finished_turn_id = self.last_finished_turn_id;
        state.unknown = self.unknown;
        state.pending_input = self
            .pending_input
            .restore(legacy_steering, self.notifications)?;
        state
            .pending_input
            .retain_recent(state.config().settings.context.notifications.recent_ids);
        // After the turn, so instructions still waiting for it count too.
        if moved_from.is_some() {
            instructions::validate_settings(
                &state,
                state.config(),
                state.resolved_tools(),
                state.estimate_correction,
            )
            .map_err(|error| error.detail().to_string())?;
        }
        validate_restored_state(&state)?;
        Ok(state)
    }
}

/// The running Turn's input as a checkpoint records it: only when a restore would not find it
/// from the Turn's `delivered_steering`, so that a user's Turn writes what Cores without the
/// record read. Nothing is recorded when no Turn has committed its input, nor after a
/// compaction reduced it: no rejected request replaces the input then.
fn recorded_turn_input(state: &HarnessState) -> Option<Option<usize>> {
    let delivered_steering = committed_input_steering(state)?;
    let turn_input = state.context.turn_input();
    (turn_input != state.context.legacy_turn_input(delivered_steering)).then_some(turn_input)
}

/// The running Turn's input found from its `delivered_steering`, for a checkpoint without the
/// record.
fn legacy_turn_input(state: &HarnessState) -> Option<usize> {
    state
        .context
        .legacy_turn_input(committed_input_steering(state)?)
}

/// The steering the running Turn delivered after its input, when the Turn has committed its
/// input and no compaction reduced it.
fn committed_input_steering(state: &HarnessState) -> Option<u32> {
    let active = state.active()?;
    (!active.is_awaiting_pre_agent_hook() && !active.input_reduced)
        .then_some(active.delivered_steering)
}

/// Waiting context count to record: only when a restore without the field would infer a different
/// count from the messages and Turn state.
fn recorded_waiting_context(state: &HarnessState) -> Option<usize> {
    let count = state.context.waiting_context_count();
    (count != legacy_waiting_context(state)).then_some(count)
}

/// Waiting context count inferred for a checkpoint written without `context.waiting_context`.
/// A finished or committed-active Turn owns its latest group rather than leaving it waiting.
fn legacy_waiting_context(state: &HarnessState) -> usize {
    match &state.turn {
        TurnState::Idle { .. } | TurnState::PostCompaction(_) | TurnState::Compacting { .. } => {
            state.context.legacy_waiting_context()
        }
        TurnState::Active(active) if active.is_awaiting_pre_agent_hook() => {
            state.context.legacy_waiting_context()
        }
        TurnState::Active(_) | TurnState::Terminal { .. } => 0,
    }
}

fn no_estimate_correction() -> f64 {
    EstimateCorrection::NONE.factor()
}

fn is_no_estimate_correction(factor: &f64) -> bool {
    EstimateCorrection::NONE.factor() == *factor
}

fn validate_restored_state(state: &HarnessState) -> Result<(), String> {
    if let TurnState::PostCompaction(hook) = &state.turn {
        validate_hook_binding_ids(&hook.bindings)?;
    }
    if state
        .last_finished_turn_id
        .as_deref()
        .is_some_and(|id| id.trim().is_empty())
    {
        return Err("checkpoint last finished turn ID must not be empty".to_string());
    }
    if let Some(active) = state.active()
        && state.context.is_empty()
        && !matches!(
            active.phase,
            ActivePhase::AwaitingHook {
                pending: PendingLifecycleHook::PreAgentTurn { .. },
                ..
            }
        )
    {
        return Err("active checkpoint must contain model context".to_string());
    }
    if state
        .active()
        .is_some_and(|active| !active.is_awaiting_pre_agent_hook())
        && state.context.waiting_context_count() > 0
    {
        return Err(
            "active checkpoint after pre-agent hook cannot have waiting context".to_string(),
        );
    }
    if state.pending_input.has_steering() && state.active().is_none() {
        return Err("pending steering requires an active turn".to_string());
    }
    if let TurnState::Terminal { turn_id, .. } = &state.turn
        && state.last_finished_turn_id.as_deref() != Some(turn_id)
    {
        return Err("terminal checkpoint last turn identity does not match".to_string());
    }
    if let Some(active) = state.active() {
        let mut pending_action_ids = HashSet::new();
        match &active.phase {
            ActivePhase::AwaitingCompletion { action_id, .. } => {
                insert_pending_action_id(&mut pending_action_ids, action_id)?;
            }
            ActivePhase::PostCompaction(hook) => {
                validate_hook_binding_ids(&hook.bindings)?;
                insert_pending_action_id(&mut pending_action_ids, &hook.id())?
            }
            ActivePhase::AwaitingCompaction { pending, .. } => {
                let Some((turn_id, iterations)) = pending.in_turn_identity() else {
                    return Err(
                        "active compaction contains a between-turn continuation".to_string()
                    );
                };
                if turn_id != active.turn_id || iterations != active.iterations {
                    return Err(
                        "active compaction continuation does not match its active turn".to_string(),
                    );
                }
                insert_pending_action_id(&mut pending_action_ids, pending.action_id())?;
            }
            ActivePhase::AwaitingHook { pending, .. } => {
                validate_hook_binding_ids(pending.hook_binding_ids())?;
                insert_pending_action_id(&mut pending_action_ids, pending.action_id())?;
            }
            ActivePhase::AwaitingToolBatch { batch, .. } => {
                validate_tool_batch_context(state, batch)?;
                for execution in &batch.executions {
                    collect_tool_execution_action_ids(
                        execution,
                        &active.turn_id,
                        &mut pending_action_ids,
                    )?;
                }
                if pending_action_ids.is_empty() {
                    return Err(
                        "active tool batch checkpoint must contain pending work".to_string()
                    );
                }
            }
        }
    }
    Ok(())
}

fn validate_tool_batch_context(state: &HarnessState, batch: &ToolBatch) -> Result<(), String> {
    let calls = tool_batch_calls_from_context(&state.context)?;
    if calls.len() != batch.executions.len()
        || calls
            .iter()
            .zip(&batch.executions)
            .any(|(call, execution)| call != &execution.call)
    {
        return Err("active tool batch does not match its assistant tool-call message".to_string());
    }
    Ok(())
}

fn tool_batch_calls_from_context(context: &ModelContext) -> Result<Vec<ToolCall>, String> {
    let Some(stored) = context.messages().last() else {
        return Err("active tool batch checkpoint is missing its assistant message".to_string());
    };
    let Message::Assistant { content, .. } = &stored.message else {
        return Err(
            "active tool batch checkpoint must follow its assistant tool-call message".to_string(),
        );
    };
    if stored.source != StoredMessageSource::History {
        return Err("active tool batch assistant message must be historical".to_string());
    }
    Ok(tool_calls_from_parts(content))
}

fn collect_tool_execution_action_ids(
    execution: &ToolExecution,
    turn_id: &str,
    ids: &mut HashSet<String>,
) -> Result<(), String> {
    let actions = match &execution.state {
        ToolExecutionState::Direct(pending) => vec![pending.action(turn_id)],
        ToolExecutionState::ProgramPending { execution, .. } => {
            let actions = execution.pending_actions(turn_id);
            if actions.is_empty() {
                return Err(
                    "pending program checkpoint must contain at least one operation".to_string(),
                );
            }
            actions
        }
        ToolExecutionState::AwaitingLargeOutputWrite { action_id, .. } => {
            return insert_pending_action_id(ids, action_id);
        }
        ToolExecutionState::Completed { .. } => return Ok(()),
    };
    for action in actions {
        match action {
            Action::Hook {
                effect_id,
                hook_binding_ids,
                ..
            } => {
                validate_hook_binding_ids(&hook_binding_ids)?;
                insert_pending_action_id(ids, &effect_id)?;
            }
            Action::RuntimeBuiltinTool { effect_id, .. }
            | Action::ProvidedTool { effect_id, .. }
            | Action::Approval { effect_id, .. } => {
                insert_pending_action_id(ids, &effect_id)?;
            }
            Action::Completion { .. } => {
                return Err(
                    "pending tool checkpoint cannot contain a completion action".to_string()
                );
            }
            Action::Filesystem { .. } => {
                return Err(
                    "pending tool checkpoint cannot contain a filesystem action".to_string()
                );
            }
        }
    }
    Ok(())
}

fn insert_pending_action_id(ids: &mut HashSet<String>, id: &str) -> Result<(), String> {
    if id.trim().is_empty() {
        return Err("pending checkpoint action ID must not be empty".to_string());
    }
    if !ids.insert(id.to_string()) {
        return Err(format!("duplicate pending checkpoint action ID {id:?}"));
    }
    Ok(())
}

fn validate_hook_binding_ids(ids: &[String]) -> Result<(), String> {
    if ids.is_empty() {
        return Err("pending checkpoint hook must contain at least one binding ID".to_string());
    }
    let mut unique = HashSet::new();
    for id in ids {
        if id.trim().is_empty() || !unique.insert(id) {
            return Err(
                "pending checkpoint hook binding IDs must be non-empty and unique".to_string(),
            );
        }
    }
    Ok(())
}

pub(super) fn validate_derived_hook_action_id(
    action_id: &str,
    subject_action_id: &str,
    point: HookPoint,
) -> Result<(), String> {
    let expected = hook_action_id(subject_action_id, point);
    if action_id != expected {
        return Err(format!(
            "checkpoint hook action ID {action_id:?} does not match derived action ID {expected:?}"
        ));
    }
    Ok(())
}
