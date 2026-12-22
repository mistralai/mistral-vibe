use serde_json::Value;

use crate::core::error::CoreError;
use crate::core::features::notifications::held_agent_input;
use crate::core::state::HarnessState;
use crate::core::step_protocol::Action;
use crate::core::step_protocol::Outcome;
use crate::core::step_protocol::configuration_update;
use crate::core::step_protocol::{DeterminismContext, HarnessCommand};
use crate::core::turn::{ReportedToolResult, TurnEvent, dispatch};
use crate::core::wire::content::validate_image_sources;
use crate::core::wire::tool::{ProtocolError, StructuredContent, ToolResult};
use crate::core::wire::user_message::UserMessageMode;

/// Classifies one Step Protocol command and delegates turn lifecycle events.
///
/// `HarnessSession` handles input ordering and transport-only resynchronization.
/// This router retains generic action correlation and reconfiguration admission;
/// the turn coordinator owns state-dependent lifecycle legality and ordering.
/// Exception: another agent's steer during the pre_agent_turn hook is classified
/// here, because dispatching it as a user message drops its `message_id`.
pub(crate) fn reduce(
    state: &mut HarnessState,
    command: HarnessCommand,
    determinism: DeterminismContext,
) -> Result<Outcome, CoreError> {
    validate_correlation(state, &command)?;
    validate_image_sources(command.content_blocks())?;

    match command {
        HarnessCommand::ApprovalCompleted {
            action_id,
            outcome,
            reason,
        } => dispatch(
            state,
            TurnEvent::Approval {
                action_id,
                resolution: Ok(outcome),
                reason,
            },
            determinism,
        ),
        HarnessCommand::ApprovalFailed { action_id, reason } => dispatch(
            state,
            TurnEvent::Approval {
                action_id,
                resolution: Err(reason),
                reason: None,
            },
            determinism,
        ),
        HarnessCommand::AgentMessage {
            turn_id,
            message,
            mode: UserMessageMode::Steer,
            message_id,
        } if state.active().is_some_and(|active| {
            active.turn_id == turn_id && active.is_awaiting_pre_agent_hook()
        }) =>
        {
            let Some(message_id) = message_id else {
                return Err(CoreError::invalid_command(
                    "agent steering during the pre_agent_turn hook requires message_id",
                ));
            };
            state.receive_notification(held_agent_input(message_id, message)?)
        }
        HarnessCommand::AgentMessage {
            turn_id,
            message,
            mode,
            ..
        } => dispatch(
            state,
            TurnEvent::UserMessage {
                turn_id,
                content: crate::core::helpers::render_agent_message(
                    message,
                    &state.config().settings.prompts.agent_messages,
                    state
                        .config()
                        .settings
                        .tools
                        .subagents
                        .messages_resume_idle_children(),
                )?,
                mode,
                output_type: None,
            },
            determinism,
        ),
        HarnessCommand::UserMessage {
            turn_id,
            content,
            mode,
            output_type,
        } => dispatch(
            state,
            TurnEvent::UserMessage {
                turn_id,
                content,
                mode,
                output_type,
            },
            determinism,
        ),
        HarnessCommand::ContextMessage { content } => {
            dispatch(state, TurnEvent::ContextMessage { content }, determinism)
        }
        HarnessCommand::ContextInput {
            turn_id,
            mode,
            content,
        } => dispatch(
            state,
            TurnEvent::ContextInput {
                turn_id,
                mode,
                content,
            },
            determinism,
        ),
        HarnessCommand::InstructionsUpsert { key, content } => dispatch(
            state,
            TurnEvent::InstructionsUpsert { key, content },
            determinism,
        ),
        HarnessCommand::InstructionsDelete { key } => {
            dispatch(state, TurnEvent::InstructionsDelete { key }, determinism)
        }
        HarnessCommand::Notification { notification } => state.receive_notification(notification),
        HarnessCommand::Compact { extra_instructions } => dispatch(
            state,
            TurnEvent::ManualCompaction { extra_instructions },
            determinism,
        ),
        HarnessCommand::Reconfigure { changes } if state.pending_action_ids().is_empty() => {
            let update = configuration_update(changes).map_err(CoreError::invalid_command)?;
            crate::core::reconfigure_in_place(state, update)?;
            Ok(Outcome::quiet())
        }
        HarnessCommand::Reconfigure { .. } => Err(invalid_state(state)),
        HarnessCommand::CompletionModelInputResyncRequested { .. } => Err(CoreError::invariant(
            "model-input resynchronization must be handled by HarnessSession",
        )),
        HarnessCommand::Interrupt {
            expected_turn_id,
            reason,
        } => dispatch(
            state,
            TurnEvent::Interrupt {
                expected_turn_id,
                reason,
            },
            determinism,
        ),
        HarnessCommand::CompletionSucceeded { action_id, result } => dispatch(
            state,
            TurnEvent::Completion {
                action_id,
                result: Ok(result),
            },
            determinism,
        ),
        HarnessCommand::CompletionFailed { action_id, error } => dispatch(
            state,
            TurnEvent::Completion {
                action_id,
                result: Err(error),
            },
            determinism,
        ),
        HarnessCommand::HookCompleted { action_id, result } => dispatch(
            state,
            TurnEvent::Hook {
                action_id,
                result: Ok(result),
            },
            determinism,
        ),
        HarnessCommand::HookFailed { action_id, error } => dispatch(
            state,
            TurnEvent::Hook {
                action_id,
                result: Err(error),
            },
            determinism,
        ),
        HarnessCommand::ToolSucceeded {
            action_id,
            call_id,
            result,
            duration_ms,
        } => dispatch(
            state,
            TurnEvent::Tool {
                action_id,
                call_id,
                report: ReportedToolResult::Succeeded(result),
                reported_duration_ms: duration_ms,
            },
            determinism,
        ),
        HarnessCommand::ToolFailed {
            action_id,
            call_id,
            result,
            duration_ms,
        } => dispatch(
            state,
            TurnEvent::Tool {
                action_id,
                call_id,
                report: ReportedToolResult::Failed(result),
                reported_duration_ms: duration_ms,
            },
            determinism,
        ),
        HarnessCommand::FilesystemSucceeded { action_id, result } => dispatch(
            state,
            TurnEvent::Filesystem {
                action_id,
                result: Ok(result),
            },
            determinism,
        ),
        HarnessCommand::FilesystemFailed { action_id, error } => dispatch(
            state,
            TurnEvent::Filesystem {
                action_id,
                result: Err(error),
            },
            determinism,
        ),
        HarnessCommand::FailTurn {
            expected_turn_id,
            action_id,
            error,
        } => dispatch(
            state,
            TurnEvent::FailTurn {
                expected_turn_id,
                action_id,
                error,
            },
            determinism,
        ),
    }
}

/// Normalizes Core-owned runtime tool output before Step duplicate detection.
///
/// The normalized command is what the receipt stores, preserving the existing
/// rule that replaying an invalid successful result is equivalent to replaying
/// the Core-generated failure for that result.
pub(crate) fn normalize_command(state: &HarnessState, command: &mut HarnessCommand) {
    let HarnessCommand::ToolSucceeded {
        action_id,
        call_id,
        result,
        duration_ms,
    } = command
    else {
        return;
    };
    let Some(name) = state
        .pending_actions()
        .into_iter()
        .find_map(|action| match action {
            Action::RuntimeBuiltinTool {
                effect_id, call, ..
            } if effect_id == *action_id => Some(call.name),
            Action::Completion { .. }
            | Action::Approval { .. }
            | Action::RuntimeBuiltinTool { .. }
            | Action::ProvidedTool { .. }
            | Action::Hook { .. }
            | Action::Filesystem { .. } => None,
        })
    else {
        return;
    };
    let Some(value) = result.structured_content() else {
        return;
    };
    if value.is_null() {
        return;
    }
    let Err(error) = state
        .resolved_tools()
        .validate_runtime_builtin_output(name, value)
    else {
        return;
    };
    *command = HarnessCommand::ToolFailed {
        action_id: action_id.clone(),
        call_id: call_id.clone(),
        result: ToolResult::Failure {
            content: Vec::new(),
            structured_content: StructuredContent::Absent,
            meta: None,
            error: ProtocolError {
                code: "runtime_builtin_output_schema_mismatch".to_string(),
                message: format!(
                    "Runtime built-in {} returned structured content that does not satisfy its Core-owned output schema: {error}",
                    name.as_str()
                ),
                retryable: false,
                details: Value::Null,
            },
        },
        duration_ms: *duration_ms,
    };
}

fn validate_correlation(state: &HarnessState, command: &HarnessCommand) -> Result<(), CoreError> {
    let Some(received_action_id) = command.correlated_action_id() else {
        return Ok(());
    };
    let pending_action_ids = state.pending_action_ids();
    if pending_action_ids
        .iter()
        .any(|action_id| action_id == received_action_id)
    {
        return Ok(());
    }
    Err(CoreError::invalid_correlation(
        received_action_id,
        pending_action_ids,
    ))
}

fn invalid_state(state: &HarnessState) -> CoreError {
    CoreError::invalid_state(state.command_state())
}
