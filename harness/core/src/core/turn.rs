mod completion;
mod lifecycle_hooks;
mod outcome;

pub(crate) use lifecycle_hooks::PendingLifecycleHook;
pub(crate) use outcome::TurnOutcome;

use std::collections::BTreeSet;

use crate::core::action_id;
use crate::core::error::CoreError;

use self::completion::AgentCompletionPlan;
use self::completion::candidate::{
    AcceptedCompletion, AcceptedCompletionContinuation, CandidateContext, CandidateHooks,
    CandidateTurn, CompletionEvent, CompletionFinish, CompletionResolution, CompletionTransition,
    CompletionWait, RetryBudget, parse_completion_result, resolve_completion,
};
use self::lifecycle_hooks::{
    HookResolution, PreAgentTurnInput, resolve_failed_lifecycle_hook, resolve_lifecycle_hook,
    turn_input_message,
};
use crate::core::features::catalogs;
use crate::core::features::compaction::{
    AgentRefusal, CompactionResolution, CompactionStartResolution, PendingCompaction,
    SummaryResolution, correct_refused_agent_request, finish_compaction_hook,
    finish_summary_request, is_context_overflow, model_input_exceeds_image_limit,
    model_input_reaches_compaction_threshold, record_reply_size, start_automatic_compaction,
    start_manual_compaction as start_manual_compaction_request,
};
use crate::core::features::instructions;
use crate::core::features::notifications::{Notification, notification_messages};
use crate::core::features::permissions::{ApprovalFailureReason, ApprovalOutcome};
use crate::core::features::repeated_tool_failure;
use crate::core::features::usage::{record_committed_usage, start_turn_usage};
use crate::core::hooks::{HookCall, HookContextMessage, HookPoint, HookResult};
use crate::core::pending_input::PendingEntry;
use crate::core::state::hook_binding_ids;
use crate::core::state::{
    ActivePhase, ActiveTurn, HarnessState, InterruptionResolution, TurnState,
};
use crate::core::step_protocol::Action;
use crate::core::step_protocol::DeterminismContext;
use crate::core::step_protocol::FilesystemResult;
use crate::core::step_protocol::{
    ActionAbandonedCause, CandidateDiscardCause, Observation, Outcome, TurnInputDiscardCause,
    TurnInputOutcome, TurnStopReason,
};
use crate::core::tools::execution::batch::{
    ToolBatchResolution, ToolBatchTransition, fail_tool_batch_hook, finish_tool_batch_action,
    finish_tool_batch_approval, finish_tool_batch_filesystem_write, finish_tool_batch_hook,
};
use crate::core::wire::completion::CompletionResult;
use crate::core::wire::content::ContentBlock;
use crate::core::wire::content::validate_non_empty_content;
use crate::core::wire::message::{Message, StoredMessage};
use crate::core::wire::tool::{ProtocolError, ToolResult};
use crate::core::wire::user_message::{OutputType, TurnInputKind, UserMessageMode};

pub(crate) enum TurnEvent {
    Approval {
        action_id: String,
        resolution: Result<ApprovalOutcome, ApprovalFailureReason>,
        /// The rejection text the model sees; see `HarnessCommand::ApprovalCompleted`.
        reason: Option<String>,
    },
    UserMessage {
        turn_id: String,
        content: Vec<ContentBlock>,
        mode: UserMessageMode,
        output_type: Option<OutputType>,
    },
    ContextMessage {
        content: Vec<ContentBlock>,
    },
    ContextInput {
        turn_id: String,
        mode: UserMessageMode,
        content: Vec<ContentBlock>,
    },
    InstructionsUpsert {
        key: String,
        content: String,
    },
    InstructionsDelete {
        key: String,
    },
    ManualCompaction {
        extra_instructions: String,
    },
    Interrupt {
        expected_turn_id: String,
        reason: Option<String>,
    },
    FailTurn {
        expected_turn_id: String,
        action_id: String,
        error: ProtocolError,
    },
    Completion {
        action_id: String,
        result: Result<CompletionResult, ProtocolError>,
    },
    Hook {
        action_id: String,
        result: Result<HookResult, ProtocolError>,
    },
    Tool {
        action_id: String,
        call_id: String,
        report: ReportedToolResult,
        /// How long the tool ran, when the Runtime measured it.
        reported_duration_ms: Option<u64>,
    },
    Filesystem {
        action_id: String,
        result: Result<FilesystemResult, ProtocolError>,
    },
}

/// Whether `event`, sent between Turns, queues a Turn, adds context
/// (including instructions upserts and deletes) or compacts. Core syncs
/// catalog notes before such an event so they come first; on a first Turn
/// this runs before a pre-agent Hook marks the Turn running.
fn reads_catalogs_from_idle(state: &HarnessState, event: &TurnEvent) -> bool {
    if !matches!(
        state.turn,
        TurnState::Idle { .. } | TurnState::Terminal { .. }
    ) {
        return false;
    }
    match event {
        TurnEvent::UserMessage {
            mode: UserMessageMode::Queue,
            ..
        }
        | TurnEvent::ContextMessage { .. }
        | TurnEvent::InstructionsUpsert { .. }
        | TurnEvent::InstructionsDelete { .. }
        | TurnEvent::ManualCompaction { .. } => true,
        TurnEvent::ContextInput {
            mode: UserMessageMode::Queue,
            content,
            ..
        } => !content.is_empty() || has_input_waiting_for_next_turn(state),
        _ => false,
    }
}

pub(crate) enum ReportedToolResult {
    Succeeded(ToolResult),
    Failed(ToolResult),
}

pub(crate) fn dispatch(
    state: &mut HarnessState,
    event: TurnEvent,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    if reads_catalogs_from_idle(state, &event) {
        catalogs::sync(state)?;
    }
    match event {
        TurnEvent::Approval {
            action_id,
            resolution,
            reason,
        } => finish_pending_approval(state, action_id, resolution, reason, determinism),
        TurnEvent::UserMessage {
            turn_id,
            content,
            mode: UserMessageMode::Queue,
            output_type,
        } if !matches!(
            state.turn,
            TurnState::PostCompaction(_) | TurnState::Compacting { .. }
        ) =>
        {
            handle_user_message(state, turn_id, content, UserMessageMode::Queue, output_type)
        }
        TurnEvent::UserMessage {
            turn_id,
            content,
            mode: UserMessageMode::Steer,
            output_type,
        } if state.active().is_some() => {
            handle_user_message(state, turn_id, content, UserMessageMode::Steer, output_type)
        }
        TurnEvent::UserMessage { .. } => Err(invalid_state(state)),

        TurnEvent::ContextMessage { content }
            if state.active().is_some() || state.pending_action_ids().is_empty() =>
        {
            handle_context_message(state, content)
        }
        TurnEvent::ContextMessage { .. } => Err(invalid_state(state)),
        TurnEvent::InstructionsUpsert { key, content }
            if state.active().is_some() || state.pending_action_ids().is_empty() =>
        {
            handle_instructions_upsert(state, key, &content)
        }
        TurnEvent::InstructionsDelete { key }
            if state.active().is_some() || state.pending_action_ids().is_empty() =>
        {
            handle_instructions_delete(state, key)
        }
        TurnEvent::InstructionsUpsert { .. } | TurnEvent::InstructionsDelete { .. } => {
            Err(invalid_state(state))
        }

        TurnEvent::ContextInput {
            turn_id,
            mode: UserMessageMode::Queue,
            content,
        } if !matches!(
            state.turn,
            TurnState::PostCompaction(_) | TurnState::Compacting { .. }
        ) =>
        {
            handle_context_input(state, turn_id, content, UserMessageMode::Queue)
        }
        TurnEvent::ContextInput {
            turn_id,
            mode: UserMessageMode::Steer,
            content,
        } if state.active().is_some() => {
            handle_context_input(state, turn_id, content, UserMessageMode::Steer)
        }
        TurnEvent::ContextInput { .. } => Err(invalid_state(state)),

        TurnEvent::ManualCompaction { extra_instructions }
            if !matches!(
                state.turn,
                TurnState::Active(_) | TurnState::PostCompaction(_) | TurnState::Compacting { .. }
            ) =>
        {
            start_manual_compaction(state, extra_instructions)
        }
        TurnEvent::ManualCompaction { .. } => Err(invalid_state(state)),

        TurnEvent::Interrupt {
            expected_turn_id,
            reason,
        } if state.active().is_some() => abandon_turn(
            state,
            expected_turn_id,
            TurnAbandonment::Interrupt {
                reason: reason.filter(|reason| !reason.trim().is_empty()),
            },
            determinism,
        ),
        TurnEvent::Interrupt {
            expected_turn_id, ..
        } if state.is_idempotent_late_interrupt(&expected_turn_id) => Ok(Outcome::quiet()),
        TurnEvent::Interrupt { .. } => Err(invalid_state(state)),

        TurnEvent::FailTurn {
            expected_turn_id,
            action_id,
            error,
        } if state.active().is_some() => abandon_turn(
            state,
            expected_turn_id,
            TurnAbandonment::RuntimeFailure { action_id, error },
            determinism,
        ),
        TurnEvent::FailTurn { .. } => Err(invalid_state(state)),

        TurnEvent::Completion { action_id, result } => {
            finish_pending_completion(state, action_id, result, determinism)
        }
        TurnEvent::Hook { action_id, result } => {
            finish_pending_hook(state, action_id, result, determinism)
        }
        TurnEvent::Tool {
            action_id,
            call_id,
            report,
            reported_duration_ms,
        } => finish_pending_tool(
            state,
            action_id,
            call_id,
            report,
            reported_duration_ms,
            determinism,
        ),
        TurnEvent::Filesystem { action_id, result } => {
            finish_pending_filesystem(state, action_id, result)
        }
    }
}

fn finish_pending_completion(
    state: &mut HarnessState,
    action_id: String,
    result: Result<CompletionResult, ProtocolError>,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    enum PendingCompletion {
        Agent,
        Compaction(Box<PendingCompaction>),
    }

    let pending = match &state.turn {
        TurnState::Compacting { pending, .. } if pending.action_id() == action_id => {
            PendingCompletion::Compaction(Box::new(pending.clone()))
        }
        TurnState::Active(active) => match &active.phase {
            ActivePhase::AwaitingCompletion {
                action_id: expected,
                ..
            } if expected == &action_id => PendingCompletion::Agent,
            ActivePhase::AwaitingCompaction { pending, .. } if pending.action_id() == action_id => {
                PendingCompletion::Compaction(Box::new(pending.clone()))
            }
            ActivePhase::PostCompaction(_)
            | ActivePhase::AwaitingToolBatch { .. }
            | ActivePhase::AwaitingHook { .. } => {
                return Err(invalid_state(state));
            }
            ActivePhase::AwaitingCompletion { .. } | ActivePhase::AwaitingCompaction { .. } => {
                return Err(invalid_state(state));
            }
        },
        TurnState::Idle { .. } | TurnState::Terminal { .. } => return Err(invalid_state(state)),
        TurnState::PostCompaction(_) | TurnState::Compacting { .. } => {
            return Err(invalid_state(state));
        }
    };
    match (pending, result) {
        (PendingCompletion::Agent, result) => {
            finish_agent_completion(state, action_id, result, determinism)
        }
        (PendingCompletion::Compaction(pending), result) => {
            let reply = match result {
                Ok(result) => Ok(parse_completion_result(result)?),
                Err(error) => Err(error),
            };
            let (outcome, resolution) = finish_summary_request(state, *pending, reply)?;
            let next = match resolution {
                SummaryResolution::Retry(pending) => install_compaction_retry(state, *pending)?,
                SummaryResolution::Resolved(resolution) => {
                    apply_compaction_resolution(state, *resolution)?
                }
            };
            Ok(outcome.after(next))
        }
    }
}

fn apply_compaction_resolution(
    state: &mut HarnessState,
    resolution: CompactionResolution,
) -> Result<Outcome, CoreError> {
    match resolution {
        CompactionResolution::RunHooks {
            pending,
            outcome,
            input_reduced,
        } => {
            if let Some(active) = state.active_mut() {
                active.input_reduced |= input_reduced;
                active.phase = ActivePhase::PostCompaction(pending);
            } else {
                state.turn = TurnState::PostCompaction(pending);
            }
            Ok(outcome.after(Outcome::action(pending_single_action(state)?)))
        }
        CompactionResolution::ContinueTurn {
            outcome,
            input_reduced,
        } => {
            if input_reduced {
                state.require_active_mut()?.input_reduced = true;
            }
            // Compaction just ran, so resume with an agent completion without
            // checking the automatic threshold again.
            state.mark_model_input_ready()?;
            let action = continue_after_compaction(state)?;
            Ok(outcome.after(outcome_for_action(state, action)?))
        }
        CompactionResolution::ReturnIdle { outcome } => {
            state.turn.become_idle();
            Ok(outcome)
        }
        CompactionResolution::FailTurn {
            mut outcome,
            turn_id,
            error,
        } => {
            outcome.observe(Observation::TurnFailed {
                turn_id,
                error: error.clone(),
            });
            state.finish_turn(TurnOutcome::Failed {
                error_unknown: Default::default(),
                unknown: Default::default(),
                error,
            })?;
            Ok(outcome)
        }
    }
}

fn install_compaction_retry(
    state: &mut HarnessState,
    pending: PendingCompaction,
) -> Result<Outcome, CoreError> {
    match &mut state.turn {
        TurnState::Compacting {
            pending: current, ..
        } => *current = pending,
        // The Turn still waits on the same compaction: its phase keeps the fields a newer build
        // saved on it (ADR 0044).
        TurnState::Active(ActiveTurn {
            phase:
                ActivePhase::AwaitingCompaction {
                    pending: current, ..
                },
            ..
        }) => *current = pending,
        TurnState::PostCompaction(_)
        | TurnState::Idle { .. }
        | TurnState::Active(_)
        | TurnState::Terminal { .. } => {
            return Err(CoreError::invariant(
                "compaction retry has no pending compaction state",
            ));
        }
    }
    Ok(Outcome::action(pending_single_action(state)?))
}

fn finish_pending_hook(
    state: &mut HarnessState,
    action_id: String,
    result: Result<HookResult, ProtocolError>,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    let pending = match &state.turn {
        TurnState::PostCompaction(hook) => Some(hook),
        TurnState::Active(active) => match &active.phase {
            ActivePhase::PostCompaction(hook) => Some(hook),
            _ => None,
        },
        _ => None,
    };
    if let Some(hook) = pending {
        if hook.id() != action_id {
            return Err(invalid_state(state));
        }
        let resolution = finish_compaction_hook(state, hook.as_ref().clone(), result)?;
        return apply_compaction_resolution(state, resolution);
    }
    let Some(phase) = state.active().map(|active| active.phase.clone()) else {
        return Err(invalid_state(state));
    };
    match (phase, result) {
        (ActivePhase::AwaitingHook { pending, .. }, Ok(result)) => {
            let resolution = resolve_lifecycle_hook(pending, action_id, result)?;
            apply_lifecycle_hook_resolution(state, resolution, determinism)
        }
        (ActivePhase::AwaitingHook { pending, .. }, Err(error)) => {
            let resolution = resolve_failed_lifecycle_hook(pending, action_id, error)?;
            apply_lifecycle_hook_resolution(state, resolution, determinism)
        }
        (ActivePhase::AwaitingToolBatch { batch, .. }, Ok(result)) => {
            let tools = state.tool_context()?;
            let resolution = finish_tool_batch_hook(tools, batch, &action_id, result, determinism)?;
            apply_tool_batch_transition(state, resolution)
        }
        (ActivePhase::AwaitingToolBatch { batch, .. }, Err(error)) => {
            let tools = state.tool_context()?;
            let resolution = fail_tool_batch_hook(tools, batch, &action_id, error, determinism)?;
            apply_tool_batch_transition(state, resolution)
        }
        (
            ActivePhase::PostCompaction(_)
            | ActivePhase::AwaitingCompletion { .. }
            | ActivePhase::AwaitingCompaction { .. },
            _,
        ) => Err(invalid_state(state)),
    }
}

fn finish_pending_tool(
    state: &mut HarnessState,
    action_id: String,
    call_id: String,
    report: ReportedToolResult,
    reported_duration_ms: Option<u64>,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    if !state.pending_tool_call_matches(&action_id, &call_id) {
        return Err(invalid_state(state));
    }
    let result = match report {
        ReportedToolResult::Succeeded(result @ ToolResult::Success { .. })
        | ReportedToolResult::Failed(result @ ToolResult::Failure { .. }) => result,
        ReportedToolResult::Succeeded(ToolResult::Failure { .. }) => {
            return Err(CoreError::invalid_command(
                "tool_succeeded requires a success result",
            ));
        }
        ReportedToolResult::Failed(ToolResult::Success { .. }) => {
            return Err(CoreError::invalid_command(
                "tool_failed requires a failure result",
            ));
        }
    };
    let Some(ActivePhase::AwaitingToolBatch { batch, .. }) =
        state.active().map(|active| active.phase.clone())
    else {
        return Err(invalid_state(state));
    };
    let tools = state.tool_context()?;
    let resolution = finish_tool_batch_action(
        tools,
        batch,
        &action_id,
        result,
        reported_duration_ms,
        determinism,
    )?;
    apply_tool_batch_transition(state, resolution)
}

fn finish_pending_filesystem(
    state: &mut HarnessState,
    action_id: String,
    result: Result<FilesystemResult, ProtocolError>,
) -> Result<Outcome, CoreError> {
    let Some(ActivePhase::AwaitingToolBatch { batch, .. }) =
        state.active().map(|active| active.phase.clone())
    else {
        return Err(invalid_state(state));
    };
    let tools = state.tool_context()?;
    let resolution = finish_tool_batch_filesystem_write(tools, batch, &action_id, result)?;
    apply_tool_batch_transition(state, resolution)
}

fn invalid_state(state: &HarnessState) -> CoreError {
    CoreError::invalid_state(state.command_state())
}

fn next_completion(state: &HarnessState) -> Result<ActivePhase, CoreError> {
    Ok(active_phase_for_agent_completion(
        plan_next_agent_completion(state)?,
    ))
}

fn plan_next_agent_completion(state: &HarnessState) -> Result<AgentCompletionPlan, CoreError> {
    let config = state.config();
    let task_scope = action_id::task_scope(&config.task_id, config.action_id_namespace.as_deref());
    let message_count = state.context.message_count();
    let compaction_count = state.compaction_count;
    let pre_llm_hook_binding_ids = hook_binding_ids(state, HookPoint::PreLlmCall, None);
    let completion_action_id = action_id::completion(&task_scope, compaction_count, message_count);
    if !pre_llm_hook_binding_ids.is_empty() {
        return Ok(AgentCompletionPlan::AwaitPreLlmHook {
            pending: Box::new(PendingLifecycleHook::pre_llm_call(
                completion_action_id,
                pre_llm_hook_binding_ids,
            )?),
        });
    }
    Ok(AgentCompletionPlan::AwaitCompletion {
        action_id: completion_action_id,
    })
}

fn active_phase_for_agent_completion(plan: AgentCompletionPlan) -> ActivePhase {
    match plan {
        AgentCompletionPlan::AwaitCompletion { action_id } => ActivePhase::AwaitingCompletion {
            unknown: Default::default(),
            action_id,
        },
        AgentCompletionPlan::AwaitPreLlmHook { pending } => ActivePhase::AwaitingHook {
            unknown: Default::default(),
            pending: *pending,
        },
    }
}

fn pending_single_action(state: &HarnessState) -> Result<Action, CoreError> {
    let mut actions = state.pending_actions();
    if actions.len() != 1 {
        return Err(CoreError::invariant(format!(
            "expected exactly one pending action, found {}",
            actions.len()
        )));
    }
    Ok(actions.pop().expect("pending action count was checked"))
}

fn install_active_phase(state: &mut HarnessState, phase: ActivePhase) -> Result<Action, CoreError> {
    state.require_active_mut()?.phase = phase;
    pending_single_action(state)
}

fn continue_after_compaction(state: &mut HarnessState) -> Result<Action, CoreError> {
    let plan = plan_next_agent_completion(state)?;
    install_active_phase(state, active_phase_for_agent_completion(plan))
}

fn start_manual_compaction(
    state: &mut HarnessState,
    extra_instructions: String,
) -> Result<Outcome, CoreError> {
    match start_manual_compaction_request(state, &extra_instructions)? {
        CompactionStartResolution::Pending(pending) => {
            state.turn = TurnState::Compacting {
                unknown: Default::default(),
                pending: *pending,
            };
            Ok(Outcome::action(pending_single_action(state)?))
        }
        CompactionStartResolution::Failed(resolution) => {
            apply_compaction_resolution(state, *resolution)
        }
    }
}

/// Installs an automatic compaction started inside the active turn.
fn apply_in_turn_compaction_start(
    state: &mut HarnessState,
    start: CompactionStartResolution,
) -> Result<Outcome, CoreError> {
    match start {
        CompactionStartResolution::Pending(pending) => {
            let action = install_active_phase(
                state,
                ActivePhase::AwaitingCompaction {
                    unknown: Default::default(),
                    pending: *pending,
                },
            )?;
            Ok(Outcome::action(action))
        }
        CompactionStartResolution::Failed(resolution) => {
            apply_compaction_resolution(state, *resolution)
        }
    }
}

/// Installs the next completion on the active turn and yields its action.
fn continue_active_turn(state: &mut HarnessState) -> Result<Action, CoreError> {
    let phase = next_completion(state)?;
    install_active_phase(state, phase)
}

fn finish_agent_completion(
    state: &mut HarnessState,
    action_id: String,
    result: Result<CompletionResult, ProtocolError>,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    let event = match result {
        Ok(result) => CompletionEvent::Succeeded { action_id, result },
        Err(error) if is_context_overflow(&error) => {
            return match correct_refused_agent_request(state, &action_id, error)? {
                AgentRefusal::Fail { outcome, error } => Ok(outcome.after(apply_completion_event(
                    state,
                    CompletionEvent::Failed { action_id, error },
                    determinism,
                )?)),
                AgentRefusal::Compact { outcome, start } => {
                    Ok(outcome.after(apply_in_turn_compaction_start(state, start)?))
                }
            };
        }
        Err(error) => CompletionEvent::Failed { action_id, error },
    };
    apply_completion_event(state, event, determinism)
}

fn apply_lifecycle_hook_resolution(
    state: &mut HarnessState,
    resolution: HookResolution,
    determinism: crate::core::step_protocol::DeterminismContext,
) -> Result<Outcome, CoreError> {
    match resolution {
        // The Turn started when Core requested its hook.
        HookResolution::PreAgentSkip { reason } => {
            let outcome = held_input_discarded(state, TurnInputDiscardCause::Skipped);
            Ok(outcome.after(finish_completed_turn(
                state,
                reason,
                Some(TurnStopReason::Skipped),
            )?))
        }
        HookResolution::PreAgentFailed { error } => {
            let mut outcome = held_input_discarded(state, TurnInputDiscardCause::Failure);
            let completed_turn_id = state.finish_turn(TurnOutcome::Failed {
                error_unknown: Default::default(),
                unknown: Default::default(),
                error: error.clone(),
            })?;
            outcome.observe(Observation::TurnFailed {
                turn_id: completed_turn_id,
                error,
            });
            Ok(outcome)
        }
        HookResolution::CommitPreAgentTurn { turn_id, message } => {
            // The Turn waiting on its pre-agent Hook holds the output type it started with.
            let output_type = state.require_active()?.output_type.clone();
            let outcome = held_input_settled(state, TurnInputOutcome::Committed);
            Ok(outcome.after(commit_turn(state, turn_id, message, output_type)?))
        }
        HookResolution::ResolveCompletion(resolution) => {
            apply_completion_event(state, CompletionEvent::Hook(resolution), determinism)
        }
    }
}

fn apply_completion_event(
    state: &mut HarnessState,
    event: CompletionEvent,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    let transition = {
        let active = state.require_active()?;
        let post_llm_hook_binding_ids = hook_binding_ids(state, HookPoint::PostLlmCall, None);
        let post_agent_hook_binding_ids = hook_binding_ids(state, HookPoint::PostAgentTurn, None);
        let tools = crate::core::tools::context::ToolContext::new(
            state.resolved_tools(),
            state.hook_binding_index(),
            &active.turn_id,
            state.context.message_count() + 1,
            state.config().settings.tools.permissions.as_ref(),
            state.program_limit(active),
            &active.connector_guidance_shown,
        );
        resolve_completion(
            CandidateContext::new(
                CandidateTurn::new(
                    active.iterations,
                    state.config().settings.turn.max_iterations,
                    state.config().settings.turn.output_limit_recovery,
                    active.output_limit_retries,
                    active.text_tool_call_retries,
                    active.output_type.is_some(),
                ),
                CandidateHooks::new(
                    post_llm_hook_binding_ids,
                    post_agent_hook_binding_ids,
                    state,
                ),
                tools,
                determinism,
            ),
            event,
        )?
    };
    apply_completion_transition(state, transition)
}

fn apply_completion_transition(
    state: &mut HarnessState,
    transition: CompletionTransition,
) -> Result<Outcome, CoreError> {
    match transition.resolution {
        CompletionResolution::Wait(wait) => {
            let phase = match *wait {
                CompletionWait::Completion(plan) => active_phase_for_agent_completion(plan),
                CompletionWait::LifecycleHook(pending) => ActivePhase::AwaitingHook {
                    unknown: Default::default(),
                    pending: *pending,
                },
            };
            let action = install_active_phase(state, phase)?;
            outcome_for_action(state, action)
        }
        CompletionResolution::Retry {
            action_id,
            next_iteration,
            feedback,
            budget,
        } => {
            let mut outcome = Outcome::quiet();
            outcome.observe(Observation::AgentCompletionCandidateDiscarded {
                turn_id: active_turn_id(state)?.to_string(),
                action_id,
                cause: CandidateDiscardCause::Retry,
            });
            let active = state.require_active_mut()?;
            active.iterations = next_iteration;
            match budget {
                RetryBudget::Hook => {}
                RetryBudget::OutputLimit => active.output_limit_retries += 1,
                RetryBudget::TextToolCall => active.text_tool_call_retries += 1,
            }
            // The discarded candidate leaves the context at the boundary its
            // request ended on, so context a hook sent precedes the feedback,
            // unless it waits for a pending steer.
            let context = state.take_context_unless_steering_waits()?;
            state.context.extend_current_turn(context);
            state.context.push_in_current_turn(feedback);
            let action = continue_active_turn(state)?;
            Ok(outcome.after(outcome_for_action(state, action)?))
        }
        CompletionResolution::Finish(finish) => apply_completion_finish(state, finish),
        CompletionResolution::Accept(accepted) => apply_accepted_completion(state, *accepted),
    }
}

fn apply_completion_finish(
    state: &mut HarnessState,
    finish: CompletionFinish,
) -> Result<Outcome, CoreError> {
    let mut outcome = Outcome::quiet();
    match finish {
        CompletionFinish::Skipped { action_id, reason } => {
            outcome.observe(Observation::AgentCompletionCandidateDiscarded {
                turn_id: active_turn_id(state)?.to_string(),
                action_id,
                cause: CandidateDiscardCause::Skipped,
            });
            outcome = outcome.after(finish_completed_turn(
                state,
                reason,
                Some(TurnStopReason::Skipped),
            )?);
        }
        CompletionFinish::Rejected {
            action_id,
            next_iteration,
            reason,
        } => {
            outcome.observe(Observation::AgentCompletionCandidateDiscarded {
                turn_id: active_turn_id(state)?.to_string(),
                action_id,
                cause: CandidateDiscardCause::Rejected,
            });
            state.require_active_mut()?.iterations = next_iteration;
            let output = vec![ContentBlock::text(reason.clone())];
            let turn_id = state.finish_turn(TurnOutcome::Rejected {
                unknown: Default::default(),
                reason,
            })?;
            outcome.observe(Observation::TurnCompleted {
                turn_id,
                output,
                stop_reason: Some(TurnStopReason::Rejected),
            });
        }
        CompletionFinish::Failed { action_id, error } => {
            outcome.observe(Observation::AgentCompletionCandidateDiscarded {
                turn_id: active_turn_id(state)?.to_string(),
                action_id,
                cause: CandidateDiscardCause::Failure {
                    error: error.clone(),
                },
            });
            outcome.observe(Observation::TurnFailed {
                turn_id: active_turn_id(state)?.to_string(),
                error: error.clone(),
            });
            remove_rejected_turn_input(state, &error)?;
            state.finish_turn(TurnOutcome::Failed {
                error_unknown: Default::default(),
                unknown: Default::default(),
                error,
            })?;
        }
    }
    Ok(outcome)
}

/// Replaces the active Turn's input in the model context with a note when the provider
/// rejected the agent request carrying it for good: sent again, the same input fails again
/// on every later Turn. A refusal that names an image also replaces each image from the
/// model's last answer on; any other refusal keeps them, since they may be valid.
/// A retryable rejection may succeed with the same request, so it keeps everything.
/// A compaction request never carries the input as it is (the in-context request ends
/// before it, the standalone one renders images as text), so its rejection removes nothing.
///
/// Runs before finishing the Turn, which adds pending steering to its group. After a
/// compaction reduced the Turn's input into its summary view, no single message is the
/// input, so the input stays; the images from the model's last answer on are still replaced.
fn remove_rejected_turn_input(
    state: &mut HarnessState,
    error: &ProtocolError,
) -> Result<(), CoreError> {
    let input_reduced = state.require_active_mut()?.input_reduced;
    if !is_rejected_request(error) || error.retryable {
        return Ok(());
    }
    if error.code == IMAGE_REJECTED_REQUEST {
        state.context.omit_images_since_last_answer();
    }
    if input_reduced {
        return Ok(());
    }
    let note = state.config().settings.prompts.rejected_input_note.clone();
    state.context.replace_rejected_turn_input(&note);
    Ok(())
}

/// The code a Runtime reports for a request the provider rejected as invalid.
const REJECTED_REQUEST: &str = "completion_rejected";

/// The code a Runtime reports for a request the provider rejected as invalid because of an
/// image it holds, such as one it cannot read. The Runtime publishes it as `REJECTED_REQUEST`.
const IMAGE_REJECTED_REQUEST: &str = "completion_image_rejected";

fn is_rejected_request(error: &ProtocolError) -> bool {
    error.code == REJECTED_REQUEST || error.code == IMAGE_REJECTED_REQUEST
}

fn apply_accepted_completion(
    state: &mut HarnessState,
    accepted: AcceptedCompletion,
) -> Result<Outcome, CoreError> {
    let AcceptedCompletion {
        action_id,
        next_iteration,
        context_tokens,
        input_tokens,
        usage,
        message,
        candidate,
        continuation,
    } = accepted;
    let active = state.require_active_mut()?;
    active.iterations = next_iteration;
    active.text_tool_call_retries = 0;
    record_reply_size(state, input_tokens, context_tokens)?;
    record_committed_usage(state, usage.as_deref());
    state.context.push_in_current_turn(message);
    let mut outcome = Outcome::quiet();
    // Even a private-only candidate settles provisional output from a retried call.
    outcome.observe(Observation::AssistantMessageCommitted {
        turn_id: active_turn_id(state)?.to_string(),
        action_id,
        candidate,
    });
    match continuation {
        AcceptedCompletionContinuation::Complete {
            output,
            stop_reason,
        } => {
            state.mark_model_input_ready()?;
            Ok(outcome.after(complete_output(state, output, stop_reason)?))
        }
        AcceptedCompletionContinuation::ToolBatch(transition) => {
            Ok(outcome.after(apply_tool_batch_transition(state, *transition)?))
        }
    }
}

fn apply_tool_batch_transition(
    state: &mut HarnessState,
    transition: ToolBatchTransition,
) -> Result<Outcome, CoreError> {
    let ToolBatchTransition {
        resolution,
        observations,
        program_calls,
        connector_guidance_printed,
    } = transition;
    let active = state.require_active_mut()?;
    active.program_calls.extend(program_calls);
    active
        .connector_guidance_shown
        .extend(connector_guidance_printed);
    let mut outcome = Outcome::quiet();
    for observation in observations {
        outcome.observe(observation);
    }
    let continuation = match resolution {
        ToolBatchResolution::AwaitingActions { batch, actions } => {
            // The batch's phase object keeps its keys: the batch advances within the same phase.
            let active = state.require_active_mut()?;
            let unknown = match &active.phase {
                ActivePhase::AwaitingToolBatch { unknown, .. } => unknown.clone(),
                _ => Default::default(),
            };
            active.phase = ActivePhase::AwaitingToolBatch { unknown, batch };
            Outcome::actions(actions)
        }
        ToolBatchResolution::ContinueTurn { messages } => {
            state
                .context
                .extend_current_turn(messages.into_iter().map(StoredMessage::visible));
            state.mark_model_input_ready()?;
            let turn_settings = &state.config().settings.turn;
            let program_calls = state.require_active()?.program_calls.as_slice();
            let max_iterations = turn_settings.max_iterations;
            // Pending steering or a notification can change the model's next call, so it
            // reaches the model before the turn stops.
            let repeated_failure = !state.has_pending_turn_input()
                && turn_settings
                    .max_identical_tool_failures
                    .is_some_and(|limit| {
                        repeated_tool_failure::limit_reached(&state.context, program_calls, limit)
                    });
            let iterations = state.require_active()?.iterations;
            if !repeated_failure
                && let Some(limit) = state.config().settings.turn.max_identical_tool_failures
            {
                let mut programs = std::mem::take(&mut state.require_active_mut()?.program_calls);
                repeated_tool_failure::retain_counted(&state.context, &mut programs, limit);
                state.require_active_mut()?.program_calls = programs;
            }
            if repeated_failure {
                // TODO: this stop does not say whether a program or a direct call reached the
                // limit, so a host cannot count the two apart.
                finish_completed_turn(
                    state,
                    vec![ContentBlock::text(repeated_tool_failure::STOP_MESSAGE)],
                    Some(TurnStopReason::RepeatedToolFailure),
                )?
            } else if max_iterations.is_some_and(|max_iterations| iterations >= max_iterations) {
                // The partial output is what a final answer would hold: the latest
                // assistant message's content, never tool results.
                let output = state.context.latest_assistant_content_in_current_turn();
                finish_completed_turn(state, output, Some(TurnStopReason::IterationLimit))?
            } else {
                let action = continue_active_turn(state)?;
                outcome_for_action(state, action)?
            }
        }
    };
    Ok(outcome.after(continuation))
}

fn finish_pending_approval(
    state: &mut HarnessState,
    action_id: String,
    resolution: Result<ApprovalOutcome, ApprovalFailureReason>,
    reason: Option<String>,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    let Some(ActivePhase::AwaitingToolBatch { batch, .. }) =
        state.active().map(|active| active.phase.clone())
    else {
        return Err(invalid_state(state));
    };
    let tools = state.tool_context()?;
    let transition =
        finish_tool_batch_approval(tools, batch, &action_id, resolution, reason, determinism)?;
    apply_tool_batch_transition(state, transition)
}

fn handle_context_message(
    state: &mut HarnessState,
    content: Vec<ContentBlock>,
) -> Result<Outcome, CoreError> {
    validate_non_empty_content(&content, "context message content")?;
    add_context(state, StoredMessage::injected(Message::context(content)))
}

/// Appends a note that delivers `content` as the live instructions for `key`,
/// even when they are already live with that text. A live key gets the note
/// that says its previous text no longer applies.
fn handle_instructions_upsert(
    state: &mut HarnessState,
    key: String,
    content: &str,
) -> Result<Outcome, CoreError> {
    instructions::validate_upsert(&key, content).map_err(CoreError::invalid_command)?;
    let note = instructions::upsert_note(state, key, content);
    instructions::admit(state, std::slice::from_ref(&note))?;
    add_context(state, note)
}

/// Appends a note that the instructions for `key` no longer apply, without the
/// history before it changing. Nothing happens when the key is not live.
fn handle_instructions_delete(state: &mut HarnessState, key: String) -> Result<Outcome, CoreError> {
    crate::core::wire::message::validate_runtime_instructions_key(&key)
        .map_err(CoreError::invalid_command)?;
    let Some(note) = instructions::delete_note(state, key) else {
        return Ok(Outcome::quiet());
    };
    add_context(state, note)
}

fn add_context(state: &mut HarnessState, message: StoredMessage) -> Result<Outcome, CoreError> {
    // During a Turn, context waits for the Turn's next Agent completion, or for the
    // one that delivers the steering or notifications admitted before it. Unlike
    // steering, it never extends a Turn that would otherwise finish: a Turn that
    // ends first commits it for the next Turn.
    if matches!(state.turn, TurnState::Active(_)) {
        state.defer_context(message)?;
        return Ok(Outcome::quiet());
    }
    if message.instructions.is_some() {
        instructions::push_note(state, message)?;
    } else {
        state.ensure_system_prompt();
        state.context.push_before_next_turn(message)?;
    }
    // Injecting context clears the previous turn's result: the session is idle
    // again, not sitting on a finished turn.
    state.turn.become_idle();
    Ok(Outcome::quiet())
}

fn handle_user_message(
    state: &mut HarnessState,
    turn_id: String,
    content: Vec<ContentBlock>,
    mode: UserMessageMode,
    output_type: Option<OutputType>,
) -> Result<Outcome, CoreError> {
    validate_turn_id(&turn_id, "user message turn_id")?;
    if let Some(output_type) = &output_type {
        output_type.validate().map_err(CoreError::invalid_command)?;
    }
    let observed_content = content.clone();
    let message = StoredMessage::visible(content_to_user_message(content)?);
    match mode {
        UserMessageMode::Queue => match &mut state.turn {
            TurnState::Idle { .. } | TurnState::Terminal { .. } => start_turn(
                state,
                turn_id,
                Some(message),
                TurnInputKind::User,
                output_type,
            ),
            TurnState::PostCompaction(_) | TurnState::Compacting { .. } => Err(
                CoreError::invalid_command("cannot start a turn while compaction is pending"),
            ),
            TurnState::Active(_) => Err(invalid_state(state)),
        },
        UserMessageMode::Steer => {
            require_active_turn_id(state, &turn_id, "steer")?;
            // A steer joins the active Turn, which keeps the output type it started with.
            if output_type.is_some() && output_type != state.require_active()?.output_type {
                return Err(CoreError::output_type_mismatch());
            }
            let mut outcome = Outcome::quiet();
            outcome.observe(Observation::TurnSteeringReceived {
                turn_id: turn_id.clone(),
                content: observed_content,
            });
            state.defer_steer(message)?;
            Ok(outcome)
        }
    }
}

/// Context that is a Turn's input. Queued while idle, it starts a Turn whose input is the
/// context, or, when the content is empty, the notifications and context admitted before it;
/// with no input at all it is refused. Steered, it joins the running Turn's steering, so it
/// extends a Turn that would otherwise finish, but as context: no `TurnSteered`.
fn handle_context_input(
    state: &mut HarnessState,
    turn_id: String,
    content: Vec<ContentBlock>,
    mode: UserMessageMode,
) -> Result<Outcome, CoreError> {
    validate_turn_id(&turn_id, "context input turn_id")?;
    match mode {
        UserMessageMode::Queue => match &state.turn {
            TurnState::Idle { .. } | TurnState::Terminal { .. } => {
                if content.is_empty() && !has_input_waiting_for_next_turn(state) {
                    return Err(CoreError::invalid_command(
                        "context input without content needs notifications or context waiting for the turn",
                    ));
                }
                let message = turn_input_message(content, TurnInputKind::Context)?;
                start_turn(state, turn_id, message, TurnInputKind::Context, None)
            }
            TurnState::PostCompaction(_) | TurnState::Compacting { .. } | TurnState::Active(_) => {
                Err(invalid_state(state))
            }
        },
        UserMessageMode::Steer => {
            require_active_turn_id(state, &turn_id, "steer")?;
            let Some(message) = turn_input_message(content, TurnInputKind::Context)? else {
                if state.has_pending_turn_input() {
                    return Ok(Outcome::quiet());
                }
                return Err(CoreError::invalid_command(
                    "context input without content needs steering or notifications waiting for the turn",
                ));
            };
            // Before the Turn's input is committed, the context joins it, ahead of the input.
            if state.require_active()?.is_awaiting_pre_agent_hook() {
                state.require_active_mut()?.pending_context.push(message);
            } else {
                state.defer_steer(message)?;
            }
            Ok(Outcome::quiet())
        }
    }
}

/// Notifications or context admitted while idle, which a Turn started now would take.
fn has_input_waiting_for_next_turn(state: &HarnessState) -> bool {
    !state.pending_input.is_empty() || state.context.has_context_waiting_for_next_turn()
}

fn content_to_user_message(content: Vec<ContentBlock>) -> Result<Message, CoreError> {
    validate_non_empty_content(&content, "user message content")?;
    Ok(Message::user(content))
}

fn outcome_for_action(state: &mut HarnessState, action: Action) -> Result<Outcome, CoreError> {
    let delivers_model_input = matches!(
        &action,
        Action::Completion {
            kind: crate::core::step_protocol::CompletionActionKind::Agent,
            ..
        }
    );
    let precedes_agent_provider_call = delivers_model_input
        || matches!(
            &action,
            Action::Hook {
                call: HookCall::PreLlmCall,
                ..
            }
        );
    if !precedes_agent_provider_call {
        return Ok(Outcome::action(action));
    }
    let outcome = if delivers_model_input {
        commit_pending_model_input(state)?
    } else {
        Outcome::quiet()
    };
    Ok(outcome.after(preflight_agent_action(state, action)?))
}

/// Commits pending input to model context in admission order. Consecutive
/// notifications share one injected message.
fn commit_pending_model_input(state: &mut HarnessState) -> Result<Outcome, CoreError> {
    // An Agent request always ends where the model accepts input, so hook context joins every
    // one, including a retry, which does not mark model input ready, unless it waits for a steer.
    if !state.require_active_mut()?.take_model_input_ready() {
        let context = state.take_context_unless_steering_waits()?;
        state.context.extend_current_turn(context);
        return Ok(Outcome::quiet());
    }
    let active = state.require_active_mut()?;
    let context = std::mem::take(&mut active.pending_context);
    let turn_id = active.turn_id.clone();
    let entries = state
        .pending_input
        .take_all(state.config().settings.context.notifications.recent_ids);
    // Context messages wait with the steering but are injected, so only the user's steering
    // counts toward finding a rejected request's input.
    let user_steering = entries
        .iter()
        .filter(|entry| matches!(entry, PendingEntry::Steering(message) if !message.is_injected()))
        .count();
    let active = state.require_active_mut()?;
    active.delivered_steering = active
        .delivered_steering
        .saturating_add(u32::try_from(user_steering).unwrap_or(u32::MAX));
    state.context.extend_current_turn(context);
    let mut outcome = Outcome::quiet();
    let mut notifications = Vec::new();
    for entry in entries {
        let message = match entry {
            PendingEntry::Notification(notification) => {
                notifications.push(notification);
                continue;
            }
            PendingEntry::Steering(message) => message,
        };
        commit_notifications(
            state,
            &turn_id,
            std::mem::take(&mut notifications),
            &mut outcome,
        )?;
        let Message::User {
            content, context, ..
        } = &message.message
        else {
            return Err(CoreError::invariant(
                "pending steering must contain user or context messages",
            ));
        };
        if !context {
            outcome.observe(Observation::TurnSteered {
                turn_id: turn_id.clone(),
                content: content.clone(),
            });
        }
        state.context.push_in_current_turn(message);
    }
    commit_notifications(state, &turn_id, notifications, &mut outcome)?;
    Ok(outcome)
}

fn commit_notifications(
    state: &mut HarnessState,
    turn_id: &str,
    notifications: Vec<Notification>,
    outcome: &mut Outcome,
) -> Result<(), CoreError> {
    state.context.extend_current_turn(notification_messages(
        &notifications,
        &state.config().settings.prompts.agent_messages,
        state
            .config()
            .settings
            .tools
            .subagents
            .messages_resume_idle_children(),
    )?);
    for notification in notifications {
        outcome.observe(Observation::NotificationDelivered {
            turn_id: turn_id.to_string(),
            notification,
        });
    }
    Ok(())
}

fn preflight_agent_action(state: &mut HarnessState, action: Action) -> Result<Outcome, CoreError> {
    if !model_input_reaches_compaction_threshold(state)? && !model_input_exceeds_image_limit(state)?
    {
        return Ok(Outcome::action(action));
    }
    let active = state.require_active()?;
    let turn_id = active.turn_id.clone();
    let iterations = active.iterations;
    let start = start_automatic_compaction(state, &turn_id, iterations)?;
    apply_in_turn_compaction_start(state, start)
}

fn start_turn(
    state: &mut HarnessState,
    turn_id: String,
    message: Option<StoredMessage>,
    input_kind: TurnInputKind,
    output_type: Option<OutputType>,
) -> Result<Outcome, CoreError> {
    start_turn_usage(state);
    let hook_binding_ids = hook_binding_ids(state, HookPoint::PreAgentTurn, None);
    let content = message.clone().map(into_user_content).unwrap_or_default();
    let mut outcome = Outcome::quiet();
    // The Turn starts when Core takes its input: a pre_agent_turn hook is its first step.
    outcome.observe(Observation::TurnStarted {
        turn_id: turn_id.clone(),
        content: content.clone(),
        input_kind,
    });
    if hook_binding_ids.is_empty() {
        return Ok(outcome.after(commit_turn(state, turn_id, message, output_type)?));
    }
    let (user_content, context_input) = match input_kind {
        TurnInputKind::User => {
            validate_non_empty_content(&content, "pre-agent user content")?;
            (content, Vec::new())
        }
        TurnInputKind::Context => (Vec::new(), content),
    };
    let context_messages = context_reaching_next_turn(state)?;
    let pending = PendingLifecycleHook::pre_agent_turn(
        turn_id.clone(),
        PreAgentTurnInput {
            user_content,
            input_kind,
            context_input,
            context_messages,
        },
        hook_binding_ids,
    )?;
    state.turn = TurnState::Active(ActiveTurn {
        queued_unknown: Default::default(),
        unknown: Default::default(),
        turn_id: turn_id.clone(),
        iterations: 0,
        phase: ActivePhase::AwaitingHook {
            unknown: Default::default(),
            pending,
        },
        pending_context: Vec::new(),
        model_input_ready: false,
        output_limit_retries: 0,
        text_tool_call_retries: 0,
        output_type,
        output_type_unknown: Default::default(),
        delivered_steering: 0,
        input_reduced: false,
        program_calls: Vec::new(),
        connector_guidance_shown: BTreeSet::new(),
    });
    outcome.absorb(Outcome::action(pending_single_action(state)?));
    Ok(outcome)
}

/// The context a Turn started now delivers before its own input, as the model reads it: the
/// notifications retained while idle, then the context messages waiting for the Turn.
fn context_reaching_next_turn(state: &HarnessState) -> Result<Vec<HookContextMessage>, CoreError> {
    let notifications = state
        .pending_input
        .entries()
        .iter()
        .filter_map(|item| match item.entry() {
            PendingEntry::Notification(notification) => Some(notification.clone()),
            PendingEntry::Steering(_) => None,
        })
        .collect::<Vec<_>>();
    let rendered = notification_messages(
        &notifications,
        &state.config().settings.prompts.agent_messages,
        state
            .config()
            .settings
            .tools
            .subagents
            .messages_resume_idle_children(),
    )?;
    Ok(rendered
        .into_iter()
        .map(into_user_content)
        .chain(state.context.context_waiting_for_next_turn())
        .map(|content| HookContextMessage {
            unknown: Default::default(),
            content,
        })
        .collect())
}

fn into_user_content(message: StoredMessage) -> Vec<ContentBlock> {
    match message.message {
        Message::User { content, .. } => content,
        _ => Vec::new(),
    }
}

fn commit_turn(
    state: &mut HarnessState,
    turn_id: String,
    message: Option<StoredMessage>,
    output_type: Option<OutputType>,
) -> Result<Outcome, CoreError> {
    // Context sent by a pre-agent hook precedes the message it reviewed; steering taken
    // while the hook decided follows the message it passed on. The turn past its hook is the
    // same turn, so it keeps the fields a newer build saved on it (ADR 0044).
    let (hook_context, pending_steer, unknown, queued_unknown, output_type_unknown) =
        match &mut state.turn {
            TurnState::Active(active) => (
                std::mem::take(&mut active.pending_context),
                state.pending_input.take_steering_items(),
                std::mem::take(&mut active.unknown),
                std::mem::take(&mut active.queued_unknown),
                std::mem::take(&mut active.output_type_unknown),
            ),
            TurnState::Idle { .. }
            | TurnState::PostCompaction(_)
            | TurnState::Compacting { .. }
            | TurnState::Terminal { .. } => Default::default(),
        };
    let mut outcome = Outcome::quiet();
    state.ensure_system_prompt();
    // Inputs retained while idle or while the hook decided precede the command that starts
    // this Turn. Other steering cannot wait here: ending a Turn commits its steering.
    let notifications = state
        .pending_input
        .take_all(state.config().settings.context.notifications.recent_ids)
        .into_iter()
        .map(|entry| match entry {
            PendingEntry::Notification(notification) => Ok(notification),
            PendingEntry::Steering(_) => Err(CoreError::invariant(
                "pending steering requires an active turn",
            )),
        })
        .collect::<Result<Vec<_>, _>>()?;
    let messages = notification_messages(
        &notifications,
        &state.config().settings.prompts.agent_messages,
        state
            .config()
            .settings
            .tools
            .subagents
            .messages_resume_idle_children(),
    )?;
    for notification in notifications {
        outcome.observe(Observation::NotificationDelivered {
            turn_id: turn_id.clone(),
            notification,
        });
    }
    // Context from the pre-agent hook is the newest context waiting for this Turn.
    for context in hook_context {
        state.context.push_before_next_turn(context)?;
    }
    state.context.extend_new_turn(&turn_id, messages, message)?;
    let phase = next_completion(state)?;
    state.turn = TurnState::Active(ActiveTurn {
        queued_unknown,
        unknown,
        turn_id,
        iterations: 0,
        phase,
        pending_context: Vec::new(),
        model_input_ready: true,
        output_limit_retries: 0,
        text_tool_call_retries: 0,
        output_type,
        output_type_unknown,
        delivered_steering: 0,
        input_reduced: false,
        program_calls: Vec::new(),
        connector_guidance_shown: BTreeSet::new(),
    });
    state.pending_input.requeue_steering(pending_steer);
    let action = pending_single_action(state)?;
    outcome.absorb(outcome_for_action(state, action)?);
    Ok(outcome)
}

/// Why the Runtime closes the active turn before the turn completes.
enum TurnAbandonment {
    /// `reason` is `None` or has non-blank text.
    Interrupt { reason: Option<String> },
    RuntimeFailure {
        action_id: String,
        error: ProtocolError,
    },
}

fn abandon_turn(
    state: &mut HarnessState,
    expected_turn_id: String,
    abandonment: TurnAbandonment,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    let (command, turn_id_label, message, discard_cause, abandoned_cause) = match &abandonment {
        TurnAbandonment::Interrupt { reason } => (
            "interrupt",
            "interrupt expected_turn_id",
            reason
                .as_deref()
                .unwrap_or("Interrupted by the runtime before completion."),
            CandidateDiscardCause::Interrupt,
            ActionAbandonedCause::Interrupt,
        ),
        TurnAbandonment::RuntimeFailure { error, .. } => (
            "fail_turn",
            "fail_turn expected_turn_id",
            error.message.as_str(),
            CandidateDiscardCause::Failure {
                error: error.clone(),
            },
            ActionAbandonedCause::RuntimeFailure,
        ),
    };
    validate_turn_id(&expected_turn_id, turn_id_label)?;
    require_active_turn_id(state, &expected_turn_id, command)?;
    let pending_ids = state.pending_action_ids();
    let input_settled = held_input_discarded(
        state,
        match abandonment {
            TurnAbandonment::Interrupt { .. } => TurnInputDiscardCause::Interrupt,
            TurnAbandonment::RuntimeFailure { .. } => TurnInputDiscardCause::Failure,
        },
    );
    if let TurnAbandonment::RuntimeFailure { action_id, .. } = &abandonment
        && !pending_ids.contains(action_id)
    {
        return Err(CoreError::invalid_correlation(action_id, pending_ids));
    }
    let resolution =
        state
            .require_active()?
            .phase
            .interrupt(&state.tool_context()?, message, determinism)?;
    let mut outcome = Outcome::quiet();
    match resolution {
        InterruptionResolution::Quiet => {}
        InterruptionResolution::Compacted(completed) => {
            outcome.observe(completed.observation(Some(expected_turn_id.clone())));
        }
        InterruptionResolution::DiscardCompletion { action_id } => {
            outcome.observe(Observation::AgentCompletionCandidateDiscarded {
                turn_id: expected_turn_id.clone(),
                action_id,
                cause: discard_cause,
            });
        }
        InterruptionResolution::CommitToolMessages { messages } => {
            state
                .context
                .extend_current_turn(messages.into_iter().map(StoredMessage::visible));
        }
    }
    // The interrupted output is read after the tool messages are committed.
    let (terminal, turn_outcome) = match abandonment {
        TurnAbandonment::Interrupt { reason } => (
            Observation::TurnInterrupted {
                turn_id: expected_turn_id.clone(),
                reason: reason.clone(),
                output: state.context.latest_assistant_content_in_current_turn(),
            },
            TurnOutcome::Interrupted {
                unknown: Default::default(),
                reason,
            },
        ),
        TurnAbandonment::RuntimeFailure { error, .. } => (
            Observation::TurnFailed {
                turn_id: expected_turn_id.clone(),
                error: error.clone(),
            },
            TurnOutcome::Failed {
                error_unknown: Default::default(),
                unknown: Default::default(),
                error,
            },
        ),
    };
    // The held input settles right before the Turn's end.
    let mut outcome = outcome.after(input_settled);
    outcome.observe(terminal);
    state.finish_turn(turn_outcome)?;
    for action_id in pending_ids {
        outcome.observe(Observation::ActionAbandoned {
            turn_id: expected_turn_id.clone(),
            action_id,
            cause: abandoned_cause,
        });
    }
    Ok(outcome)
}

fn validate_turn_id(turn_id: &str, label: &str) -> Result<(), CoreError> {
    if turn_id.trim().is_empty() {
        return Err(CoreError::invalid_command(format!(
            "{label} must not be empty"
        )));
    }
    Ok(())
}

fn require_turn_id(label: &str, expected: &str, actual: &str) -> Result<(), CoreError> {
    if expected == actual {
        return Ok(());
    }
    Err(CoreError::invalid_command(format!(
        "{label} mismatch: expected {expected:?}, got {actual:?}"
    )))
}

fn require_active_turn_id(
    state: &HarnessState,
    actual: &str,
    command: &str,
) -> Result<(), CoreError> {
    let expected = state.active_turn_id().ok_or_else(|| {
        CoreError::invalid_command(format!("cannot {command} a session without an active turn"))
    })?;
    require_turn_id(&format!("{command} turn"), expected, actual)
}

fn active_turn_id(state: &HarnessState) -> Result<&str, CoreError> {
    Ok(state.require_active()?.turn_id.as_str())
}

/// `stop_reason`: why the final reply ends the turn early, such as `OutputLimit`. The turn
/// ends at its iteration limit instead when steering or a notification is still pending.
fn complete_output(
    state: &mut HarnessState,
    output: Vec<ContentBlock>,
    stop_reason: Option<TurnStopReason>,
) -> Result<Outcome, CoreError> {
    let iterations = state.require_active()?.iterations;
    let has_pending_turn_input = state.has_pending_turn_input();
    if has_pending_turn_input
        && state
            .config()
            .settings
            .turn
            .max_iterations
            .is_none_or(|max_iterations| iterations < max_iterations)
    {
        let action = continue_active_turn(state)?;
        return outcome_for_action(state, action);
    }
    let stop_reason = if has_pending_turn_input {
        Some(TurnStopReason::IterationLimit)
    } else {
        stop_reason
    };
    finish_completed_turn(state, output, stop_reason)
}

fn finish_completed_turn(
    state: &mut HarnessState,
    output: Vec<ContentBlock>,
    stop_reason: Option<TurnStopReason>,
) -> Result<Outcome, CoreError> {
    let turn_id = state.finish_turn(TurnOutcome::Completed {
        unknown: Default::default(),
        output: output.clone(),
    })?;
    let mut outcome = Outcome::quiet();
    outcome.observe(Observation::TurnCompleted {
        turn_id,
        output,
        stop_reason,
    });

    Ok(outcome)
}

/// The settling of the input the active Turn's `pre_agent_turn` hook still holds, discarded by
/// `cause`, or nothing when no hook holds it. Read before the Turn ends: no model call read
/// that input, and the Turn's end follows.
fn held_input_discarded(state: &HarnessState, cause: TurnInputDiscardCause) -> Outcome {
    held_input_settled(state, TurnInputOutcome::Discarded { cause })
}

/// The settling of the input the active Turn's `pre_agent_turn` hook still holds, with that
/// input: the Turn's message as the hook received it and each steer held with it, in order.
/// Nothing when no hook holds the input. Read while the hook still holds it, before the input
/// is committed or the Turn ends.
fn held_input_settled(state: &HarnessState, outcome: TurnInputOutcome) -> Outcome {
    let mut settled = Outcome::quiet();
    if let Some(active) = state.active()
        && let ActivePhase::AwaitingHook {
            pending: PendingLifecycleHook::PreAgentTurn { user_content, .. },
            ..
        } = &active.phase
    {
        let steering = state
            .pending_input
            .steering()
            .filter_map(|stored| match &stored.message {
                crate::core::Message::User {
                    content,
                    context: false,
                    ..
                } => Some(content.clone()),
                _ => None,
            })
            .collect();
        settled.observe(Observation::TurnInputSettled {
            turn_id: active.turn_id.clone(),
            outcome,
            content: user_content.clone(),
            steering,
        });
    }
    settled
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::features::compaction::record_exact_request_tokens;
    use crate::core::testing::*;

    #[test]
    fn an_exact_request_count_at_the_threshold_starts_compaction_on_its_own() {
        let mut state = started_with(with_threshold(1_000_000));
        let action = pending_single_action(&state).unwrap();
        assert!(!model_input_reaches_compaction_threshold(&state).unwrap());

        record_exact_request_tokens(&mut state, 1_000_000);
        preflight_agent_action(&mut state, action).unwrap();

        assert!(matches!(
            state.require_active().unwrap().phase,
            ActivePhase::AwaitingCompaction { .. }
        ));
    }

    #[test]
    fn interrupt_closes_an_open_tool_call() {
        let running = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({"code": "async function main() { return tools.file_system.read_file({ path: 'artifact.txt' }); }"}),
            ),
        );

        let interrupted = advance(
            running.state,
            HarnessCommand::Interrupt {
                expected_turn_id: "turn-1".to_string(),
                reason: Some("stop now".to_string()),
            },
        )
        .unwrap();

        assert_eq!(interrupted.effect, None);
        assert!(matches!(
            turn_outcome(&interrupted.state),
            Some(TurnOutcome::Interrupted { .. })
        ));
        assert!(
            interrupted
                .state
                .context
                .messages()
                .last()
                .is_some_and(|message| {
                    message_role(&message.message) == Role::Tool
                        && message_text(message).contains("stop now")
                })
        );
    }
}
