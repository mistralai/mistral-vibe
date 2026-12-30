use std::collections::HashSet;

use serde::{Deserialize, Serialize};

use crate::core::action_id;
use crate::core::features::large_output::{CharacterLimits, PendingWrite};
use crate::core::features::permissions::GrantKey;
use crate::core::hooks::HookPoint;
use crate::core::hooks::hook_action_id;
use crate::core::tools::execution::external_call::{
    ApprovalName, ExternalCallStage, PendingExternalCall,
};
use crate::core::tools::execution::{
    LargeOutputSource, ToolBatch, ToolExecution, ToolExecutionState,
};
use crate::core::tools::external::{
    ExternalTool, ExternalToolCall, ToolOrigin, effect_id_for_operation,
};
use crate::core::wire::message::{Message, ToolOutcome, UnknownFields};
use crate::core::wire::tool::ToolCall;

use super::program::CheckpointProgramExecution;
use super::schema::{CheckpointContent, CheckpointExternalTool, CheckpointToolResult};
use super::validate_derived_hook_action_id;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(super) struct CheckpointToolBatch {
    executions: Vec<CheckpointToolExecutionState>,
    /// Keys the batch object carries beyond `executions`.
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointToolBatch {
    pub(super) fn capture(batch: &ToolBatch) -> Result<Self, String> {
        validate_tool_batch(&batch.executions)?;
        Ok(Self {
            executions: batch
                .executions
                .iter()
                .map(|execution| {
                    CheckpointToolExecutionState::capture(&execution.state, &execution.call)
                })
                .collect::<Result<_, String>>()?,
            unknown: batch.unknown.clone(),
        })
    }

    pub(super) fn restore(self, model_calls: Vec<ToolCall>) -> Result<ToolBatch, String> {
        if self.executions.is_empty() {
            return Err("tool batch must contain at least one execution".to_string());
        }
        if self.executions.len() != model_calls.len() {
            return Err(
                "active tool batch does not match its assistant tool-call message".to_string(),
            );
        }
        let unknown = self.unknown;
        let executions = self
            .executions
            .into_iter()
            .zip(model_calls)
            .map(|(execution, call)| {
                let state = execution.restore(&call)?;
                Ok::<_, String>(ToolExecution { call, state })
            })
            .collect::<Result<Vec<_>, _>>()?;
        validate_tool_batch(&executions)?;
        Ok(ToolBatch {
            executions,
            unknown,
        })
    }
}

#[allow(clippy::large_enum_variant)]
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
// Each variant keeps the fields a newer build wrote on the execution, as ADR 0044 asks.
// Serde flattens them onto the variant: a flatten on a wrapper of this enum would leave
// the variant's own fields in the kept map.
enum CheckpointToolExecutionState {
    DirectAwaitingApproval {
        grant_key: String,
        call: CheckpointExternalTool,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    DirectAwaitingPreHook {
        hook_binding_ids: Vec<String>,
        call: CheckpointExternalTool,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    DirectPending {
        call: CheckpointExternalTool,
        /// Earlier V1 checkpoints do not record it.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        dispatched_at_unix_ms: Option<u64>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    DirectAwaitingPostHook {
        hook_binding_ids: Vec<String>,
        call: CheckpointExternalTool,
        result: CheckpointToolResult,
        /// Earlier V1 checkpoints do not record it, nor one that was 0.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        duration_ms: Option<u64>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    ProgramPending {
        execution: CheckpointProgramExecution,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    AwaitingLargeOutputWrite {
        source: CheckpointLargeOutputSource,
        pending: CheckpointPendingLargeOutputWrite,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Completed {
        result: CheckpointCompletedToolResult,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointToolExecutionState {
    fn capture(state: &ToolExecutionState, model_call: &ToolCall) -> Result<Self, String> {
        let model_call_id = &model_call.id;
        match state {
            ToolExecutionState::Direct(PendingExternalCall {
                call,
                call_unknown,
                stage,
            }) => match stage {
                ExternalCallStage::AwaitingApproval {
                    approval_action_id,
                    grant_key,
                    unknown,
                    ..
                } => {
                    let expected_action_id = action_id::approval(&call.action_id);

                    if approval_action_id != &expected_action_id {
                        return Err(format!(
                            "checkpoint approval action ID {approval_action_id:?} does not match derived action ID {expected_action_id:?}"
                        ));
                    }

                    Ok(Self::DirectAwaitingApproval {
                        grant_key: grant_key.as_str().to_owned(),
                        call: capture_external_tool_call(
                            call,
                            model_call_id,
                            ToolOrigin::TopLevel,
                            call_unknown,
                        )?,
                        unknown: unknown.clone(),
                    })
                }
                ExternalCallStage::AwaitingPreHook {
                    hook_action_id,
                    hook_binding_ids,
                    unknown,
                } => {
                    validate_tool_hook_action_id(
                        hook_action_id,
                        model_call_id,
                        ToolOrigin::TopLevel,
                        HookPoint::PreToolCall,
                    )?;
                    Ok(Self::DirectAwaitingPreHook {
                        hook_binding_ids: hook_binding_ids.clone(),
                        call: capture_external_tool_call(
                            call,
                            model_call_id,
                            ToolOrigin::TopLevel,
                            call_unknown,
                        )?,
                        unknown: unknown.clone(),
                    })
                }
                ExternalCallStage::Pending {
                    dispatched_at_unix_ms,
                    unknown,
                } => Ok(Self::DirectPending {
                    call: capture_external_tool_call(
                        call,
                        model_call_id,
                        ToolOrigin::TopLevel,
                        call_unknown,
                    )?,
                    dispatched_at_unix_ms: *dispatched_at_unix_ms,
                    unknown: unknown.clone(),
                }),
                ExternalCallStage::AwaitingPostHook {
                    hook_action_id,
                    hook_binding_ids,
                    result,
                    duration_ms,
                    unknown,
                    result_unknown,
                } => {
                    validate_tool_hook_action_id(
                        hook_action_id,
                        model_call_id,
                        ToolOrigin::TopLevel,
                        HookPoint::PostToolCall,
                    )?;
                    Ok(Self::DirectAwaitingPostHook {
                        hook_binding_ids: hook_binding_ids.clone(),
                        call: capture_external_tool_call(
                            call,
                            model_call_id,
                            ToolOrigin::TopLevel,
                            call_unknown,
                        )?,
                        result: CheckpointToolResult::capture(result, result_unknown),
                        duration_ms: *duration_ms,
                        unknown: unknown.clone(),
                    })
                }
            },
            ToolExecutionState::ProgramPending { execution, unknown } => Ok(Self::ProgramPending {
                execution: CheckpointProgramExecution::capture(execution, model_call)?,
                unknown: unknown.clone(),
            }),
            ToolExecutionState::AwaitingLargeOutputWrite {
                action_id: pending_action_id,
                source,
                pending,
                unknown,
            } => {
                let origin = match source {
                    LargeOutputSource::Direct { .. } => "direct",
                    LargeOutputSource::RunTypescript { .. } => "run_typescript",
                };
                let expected_action_id = action_id::filesystem("write", origin, model_call_id);
                if pending_action_id != &expected_action_id {
                    return Err(format!(
                        "checkpoint filesystem write action ID {pending_action_id:?} does not match derived action ID {expected_action_id:?}"
                    ));
                }
                Ok(Self::AwaitingLargeOutputWrite {
                    source: CheckpointLargeOutputSource::capture(source, model_call_id)?,
                    pending: CheckpointPendingLargeOutputWrite::capture(pending)?,
                    unknown: unknown.clone(),
                })
            }
            ToolExecutionState::Completed {
                message,
                unknown,
                result_unknown,
            } => Ok(Self::Completed {
                result: CheckpointCompletedToolResult::capture(
                    message,
                    model_call,
                    result_unknown,
                )?,
                unknown: unknown.clone(),
            }),
        }
    }

    /// Returns the state, with the fields a newer build wrote on each of its objects.
    fn restore(self, model_call: &ToolCall) -> Result<ToolExecutionState, String> {
        let model_call_id = &model_call.id;
        let restore_call = |call: CheckpointExternalTool| {
            restore_external_tool_call(
                call,
                model_call_id,
                ToolOrigin::TopLevel,
                model_call.name.clone(),
            )
        };
        Ok(match self {
            Self::DirectAwaitingApproval {
                grant_key,
                call,
                unknown,
            } => {
                let (call, call_unknown) = restore_call(call);
                let stage = ExternalCallStage::AwaitingApproval {
                    approval_action_id: action_id::approval(&call.action_id),
                    grant_key: GrantKey::try_from(grant_key)?,
                    name: ApprovalName::Direct,
                    unknown,
                };
                ToolExecutionState::Direct(PendingExternalCall {
                    call,
                    call_unknown,
                    stage,
                })
            }
            Self::DirectAwaitingPreHook {
                hook_binding_ids,
                call,
                unknown,
            } => {
                let (call, call_unknown) = restore_call(call);
                let stage = ExternalCallStage::AwaitingPreHook {
                    hook_action_id: hook_action_id(&call.action_id, HookPoint::PreToolCall),
                    hook_binding_ids,
                    unknown,
                };
                ToolExecutionState::Direct(PendingExternalCall {
                    call,
                    call_unknown,
                    stage,
                })
            }
            Self::DirectPending {
                call,
                dispatched_at_unix_ms,
                unknown,
            } => {
                let (call, call_unknown) = restore_call(call);
                let stage = ExternalCallStage::Pending {
                    dispatched_at_unix_ms,
                    unknown,
                };
                ToolExecutionState::Direct(PendingExternalCall {
                    call,
                    call_unknown,
                    stage,
                })
            }
            Self::DirectAwaitingPostHook {
                hook_binding_ids,
                call,
                result,
                duration_ms,
                unknown,
            } => {
                let (call, call_unknown) = restore_call(call);
                let (result, result_unknown) = result.restore("post-tool hook result content")?;
                let stage = ExternalCallStage::AwaitingPostHook {
                    hook_action_id: hook_action_id(&call.action_id, HookPoint::PostToolCall),
                    hook_binding_ids,
                    result,
                    duration_ms,
                    unknown,
                    result_unknown,
                };
                ToolExecutionState::Direct(PendingExternalCall {
                    call,
                    call_unknown,
                    stage,
                })
            }
            Self::ProgramPending { execution, unknown } => ToolExecutionState::ProgramPending {
                execution: execution.restore(model_call)?,
                unknown,
            },
            Self::AwaitingLargeOutputWrite {
                source,
                pending,
                unknown,
            } => {
                let source = source.restore(model_call_id, model_call.name.clone());
                let origin = match source {
                    LargeOutputSource::Direct { .. } => "direct",
                    LargeOutputSource::RunTypescript { .. } => "run_typescript",
                };
                ToolExecutionState::AwaitingLargeOutputWrite {
                    action_id: action_id::filesystem("write", origin, model_call_id),
                    source,
                    pending: pending.restore()?,
                    unknown,
                }
            }
            Self::Completed { result, unknown } => {
                let (message, result_unknown) = result.restore(model_call);
                ToolExecutionState::Completed {
                    message,
                    unknown,
                    result_unknown,
                }
            }
        })
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
enum CheckpointLargeOutputSource {
    Direct {
        call: CheckpointExternalTool,
        /// Absent in checkpoints of earlier releases.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        duration_ms: Option<u64>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    RunTypescript {
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointLargeOutputSource {
    fn capture(source: &LargeOutputSource, model_call_id: &str) -> Result<Self, String> {
        match source {
            LargeOutputSource::Direct {
                call,
                call_unknown,
                duration_ms,
                unknown,
            } => Ok(Self::Direct {
                call: capture_external_tool_call(
                    call,
                    model_call_id,
                    ToolOrigin::TopLevel,
                    call_unknown,
                )?,
                duration_ms: *duration_ms,
                unknown: unknown.clone(),
            }),
            LargeOutputSource::RunTypescript { unknown } => Ok(Self::RunTypescript {
                unknown: unknown.clone(),
            }),
        }
    }

    /// Returns the source, with the fields of its object and of its call.
    fn restore(self, model_call_id: &str, invocation_name: String) -> LargeOutputSource {
        match self {
            Self::Direct {
                call,
                duration_ms,
                unknown,
            } => {
                let (call, call_unknown) = restore_external_tool_call(
                    call,
                    model_call_id,
                    ToolOrigin::TopLevel,
                    invocation_name,
                );
                LargeOutputSource::Direct {
                    call,
                    call_unknown,
                    duration_ms,
                    unknown,
                }
            }
            Self::RunTypescript { unknown } => LargeOutputSource::RunTypescript { unknown },
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
struct CheckpointPendingLargeOutputWrite {
    relative_path: String,
    serialized: String,
    original_result: CheckpointToolResult,
    tool_name: String,
    max_output_characters: usize,
    model_visible_output_characters: usize,
    type_definition: String,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointPendingLargeOutputWrite {
    fn capture(pending: &PendingWrite) -> Result<Self, String> {
        let limits = pending.limits();
        if pending.relative_path().trim().is_empty()
            || pending.serialized().is_empty()
            || pending.tool_name().trim().is_empty()
            || pending.type_definition().trim().is_empty()
        {
            return Err("pending large-output write contains an empty required field".to_string());
        }
        Ok(Self {
            relative_path: pending.relative_path().to_string(),
            serialized: pending.serialized().to_string(),
            original_result: CheckpointToolResult::capture(
                pending.original_result(),
                pending.original_result_unknown(),
            ),
            tool_name: pending.tool_name().to_string(),
            max_output_characters: limits.max_output,
            model_visible_output_characters: limits.model_visible_output,
            type_definition: pending.type_definition().to_string(),
            unknown: pending.unknown().clone(),
        })
    }

    /// Returns the write, with the fields of its object and of its original result.
    fn restore(self) -> Result<PendingWrite, String> {
        let (original_result, original_result_unknown) = self
            .original_result
            .restore("pending large-output write result content")?;
        Ok(PendingWrite::restore(
            self.relative_path,
            self.serialized,
            original_result,
            self.tool_name,
            CharacterLimits {
                max_output: self.max_output_characters,
                model_visible_output: self.model_visible_output_characters,
            },
            self.type_definition,
        )
        .with_unknown(self.unknown, original_result_unknown))
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
enum CheckpointCompletedToolResult {
    Success {
        content: CheckpointContent,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Failure {
        content: CheckpointContent,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointCompletedToolResult {
    fn capture(
        message: &Message,
        model_call: &ToolCall,
        unknown: &UnknownFields,
    ) -> Result<Self, String> {
        let Message::Tool {
            tool_call_id,
            name,
            outcome,
            content,
            meta,
            ..
        } = message
        else {
            return Err(
                "completed checkpoint tool execution must contain a tool message".to_string(),
            );
        };
        if tool_call_id != &model_call.id || name != &model_call.name {
            return Err(
                "completed checkpoint tool message does not match its model call".to_string(),
            );
        }
        if meta.is_some() {
            return Err("completed checkpoint tool message cannot contain metadata".to_string());
        }
        Ok(match outcome {
            ToolOutcome::Success => Self::Success {
                content: CheckpointContent::capture(content),
                unknown: unknown.clone(),
            },
            ToolOutcome::Failure => Self::Failure {
                content: CheckpointContent::capture(content),
                unknown: unknown.clone(),
            },
        })
    }

    /// Returns the message and the fields of its object.
    fn restore(self, model_call: &ToolCall) -> (Message, UnknownFields) {
        let (outcome, content, unknown) = match self {
            Self::Success { content, unknown } => (ToolOutcome::Success, content, unknown),
            Self::Failure { content, unknown } => (ToolOutcome::Failure, content, unknown),
        };
        (
            Message::tool(
                model_call.id.clone(),
                model_call.name.clone(),
                outcome,
                content.into_blocks_unchecked(),
                None,
            ),
            unknown,
        )
    }
}

pub(super) fn validate_external_tool_call(
    call: &ExternalToolCall,
    operation_id: &str,
    expected_origin: ToolOrigin,
) -> Result<(), String> {
    if call.origin != expected_origin {
        return Err(format!(
            "tool call {:?} has an invalid checkpoint origin",
            call.call_id
        ));
    }
    if call.call_id != operation_id {
        return Err(format!(
            "checkpoint tool call ID {:?} does not match parent operation ID {operation_id:?}",
            call.call_id
        ));
    }
    let expected_action_id = effect_id_for_operation(expected_origin, operation_id);
    if call.action_id != expected_action_id {
        return Err(format!(
            "checkpoint tool action ID {:?} does not match derived action ID {expected_action_id:?}",
            call.action_id
        ));
    }
    Ok(())
}

pub(super) fn capture_external_tool_call(
    call: &ExternalToolCall,
    operation_id: &str,
    expected_origin: ToolOrigin,
    kept: &UnknownFields,
) -> Result<CheckpointExternalTool, String> {
    validate_external_tool_call(call, operation_id, expected_origin)?;
    Ok(CheckpointExternalTool::capture(&call.call, kept))
}

/// Returns the call and the fields its external tool object carried.
pub(super) fn restore_external_tool_call(
    call: CheckpointExternalTool,
    operation_id: &str,
    origin: ToolOrigin,
    invocation_name: String,
) -> (ExternalToolCall, UnknownFields) {
    let (tool, unknown) = call.restore(invocation_name);
    (
        ExternalToolCall {
            action_id: effect_id_for_operation(origin, operation_id),
            call_id: operation_id.to_string(),
            origin,
            call: tool,
        },
        unknown,
    )
}

pub(super) fn validate_tool_hook_action_id(
    action_id: &str,
    operation_id: &str,
    origin: ToolOrigin,
    point: HookPoint,
) -> Result<(), String> {
    validate_derived_hook_action_id(
        action_id,
        &effect_id_for_operation(origin, operation_id),
        point,
    )
}

fn validate_tool_batch(executions: &[ToolExecution]) -> Result<(), String> {
    if executions.is_empty() {
        return Err("tool batch must contain at least one execution".to_string());
    }
    let mut call_ids = HashSet::new();
    for execution in executions {
        validate_tool_execution(execution)?;
        if !call_ids.insert(execution.call.id.as_str()) {
            return Err(format!(
                "duplicate tool call ID {:?} in checkpoint",
                execution.call.id
            ));
        }
    }
    Ok(())
}

fn validate_tool_execution(execution: &ToolExecution) -> Result<(), String> {
    let model_call = &execution.call;
    if model_call.id.trim().is_empty() || model_call.name.trim().is_empty() {
        return Err("checkpoint tool call identity must not be empty".to_string());
    }
    if model_call
        .argument_error
        .as_deref()
        .is_some_and(|error| error.trim().is_empty())
    {
        return Err("checkpoint tool argument error must not be empty".to_string());
    }
    if model_call.argument_error.is_some()
        && !matches!(execution.state, ToolExecutionState::Completed { .. })
    {
        return Err(
            "checkpoint tool call with invalid arguments must already be completed".to_string(),
        );
    }
    match &execution.state {
        ToolExecutionState::Direct(pending) => {
            validate_direct_tool_call(model_call, &pending.call)?;
            return Ok(());
        }
        ToolExecutionState::ProgramPending { .. } => return Ok(()),
        ToolExecutionState::AwaitingLargeOutputWrite { source, .. } => {
            if let LargeOutputSource::Direct { call, .. } = source {
                validate_direct_tool_call(model_call, call)?;
            }
            return Ok(());
        }
        ToolExecutionState::Completed { .. } => {}
    }
    let ToolExecutionState::Completed { message, .. } = &execution.state else {
        unreachable!();
    };
    message
        .validate()
        .map_err(|error| error.detail().to_string())?;
    let Message::Tool {
        tool_call_id,
        name,
        outcome,
        ..
    } = message
    else {
        return Err("completed checkpoint tool execution must contain a tool message".to_string());
    };
    if tool_call_id != &model_call.id || name != &model_call.name {
        return Err("completed checkpoint tool message does not match its model call".to_string());
    }
    if model_call.argument_error.is_some() && outcome != &ToolOutcome::Failure {
        return Err(
            "checkpoint tool call with invalid arguments must contain a failure message"
                .to_string(),
        );
    }
    Ok(())
}

fn validate_direct_tool_call(
    model_call: &ToolCall,
    external_call: &ExternalToolCall,
) -> Result<(), String> {
    validate_external_tool_identity(&external_call.call)?;
    let Some(direct_name) = external_call.call.direct_model_name() else {
        return Err(format!(
            "checkpoint direct tool call {:?} targets a programmatic-only built-in",
            model_call.id
        ));
    };
    if model_call.name != direct_name {
        return Err(format!(
            "checkpoint direct tool call {:?} names {:?}, but its external call targets {direct_name:?}",
            model_call.id, model_call.name
        ));
    }
    Ok(())
}

pub(super) fn validate_external_tool_identity(tool: &ExternalTool) -> Result<(), String> {
    if let ExternalTool::Provided {
        group_name,
        tool_name,
        ..
    } = tool
        && (group_name.trim().is_empty() || tool_name.trim().is_empty())
    {
        return Err("checkpoint provided-tool identity must not be empty".to_string());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn completed_tool_result_keeps_unknown_fields_in_its_blocks_and_writes_them_back() {
        let value = json!({
            "type": "failure",
            "content": [{ "type": "text", "text": "no such file", "future_block": true }],
            "future_result": true
        });

        let decoded: CheckpointCompletedToolResult = serde_json::from_value(value.clone()).unwrap();

        assert_eq!(serde_json::to_value(decoded).unwrap(), value);
    }
}
