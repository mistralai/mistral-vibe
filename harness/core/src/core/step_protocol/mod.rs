use std::collections::HashSet;

mod action;
mod command_state;
mod determinism;
mod observation;

pub(crate) use action::{
    Action, CompletionActionKind, CompletionPurpose, FilesystemOperation, ModelInputUpdate,
    ModelMessageUpdate, ModelToolCatalogUpdate, ToolDefinition,
};
pub(crate) use command_state::CommandState;
pub(crate) use determinism::DeterminismContext;
#[cfg(test)]
pub(crate) use observation::AcceptedToolResult;
pub(crate) use observation::{
    ActionAbandonedCause, CandidateDiscardCause, Observation, Outcome, ToolDiscoveryKind,
    ToolDiscoverySummary, Transition, TurnStopReason, WarningCode,
};

use crate::core::capabilities::HarnessCapabilitySet;
use crate::core::capabilities::PluginContextDefinition;
use crate::core::config::{HarnessConfigUpdate, HarnessSettings};
use crate::core::features::compaction::CompactionTrigger;
use crate::core::features::notifications::Notification;
use crate::core::features::permissions::{ApprovalFailureReason, ApprovalOutcome};
use crate::core::features::usage::CommittedTokenUsage;
use crate::core::helpers::AgentMessageContext;
use crate::core::hooks::{
    CompletionHookOutput, HookPoint, HookResult, PreAgentTurnOutput, PreLlmCallOutput,
    PreToolCallOutput,
};
use crate::core::wire::completion::{
    AgentCompletionAcceptance, CompletionResult, CompletionResultPart,
};
use crate::core::wire::content::ContentBlock;
use crate::core::wire::tool::{ProtocolError, ToolResult};
use crate::core::wire::user_message::{OutputType, UserMessageMode};
use serde::Deserialize;
use serde::Serialize;
use serde_json::Value;

pub(crate) const STEP_PROTOCOL_VERSION: u8 = 1;

/// The largest integer every JSON reader holds exactly (2**53 - 1). Core refuses
/// a client's integer above it rather than let another reader round it.
pub(crate) const MAX_SAFE_JSON_INTEGER: u64 = 9_007_199_254_740_991;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct HarnessInput {
    pub(super) protocol_version: u8,
    pub(super) input_id: u64,
    pub(super) determinism: DeterminismContext,
    pub(super) command: HarnessCommand,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct SessionTransition {
    pub(super) protocol_version: u8,
    pub(super) input_id: u64,
    pub(super) next: HarnessNextAction,
    pub(super) observations: Vec<Observation>,
    pub(super) turn: Turn,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum HarnessActionDirective {
    Dispatch { action: Action },
    Keep { action_id: String },
    Refresh { action: Action },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum HarnessNextAction {
    None,
    Actions {
        directives: Vec<HarnessActionDirective>,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum HarnessApplyResult {
    Accepted { transition: Box<SessionTransition> },
    Rejected { rejection: HarnessCommandRejection },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum HarnessCommandRejection {
    QueueFull,
    StaleInput {
        received_input_id: u64,
        last_accepted_input_id: u64,
    },
    OutOfOrderInput {
        received_input_id: u64,
        expected_input_id: u64,
    },
    InputConflict {
        input_id: u64,
    },
    InvalidState {
        command_type: String,
        state: CommandState,
    },
    InvalidCorrelation {
        received_action_id: String,
        pending_action_ids: Vec<String>,
    },
    InvalidCommand {
        error: Box<ProtocolError>,
    },
}

pub(crate) fn invalid_command(message: impl Into<String>) -> HarnessCommandRejection {
    coded_invalid_command("invalid_command", message)
}

/// The code of a steer whose output type is not the active Turn's.
pub(crate) const OUTPUT_TYPE_MISMATCH_CODE: &str = "output_type_mismatch";

pub(crate) fn coded_invalid_command(
    code: &str,
    message: impl Into<String>,
) -> HarnessCommandRejection {
    rejection(code, message.into(), Value::Null)
}

/// A refused configuration: `details.field` names the refused setting, so a
/// Runtime can tell which one without reading the message.
pub(crate) fn invalid_configuration(
    field: &str,
    message: impl Into<String>,
) -> HarnessCommandRejection {
    rejection(
        "invalid_command",
        message.into(),
        serde_json::json!({ "field": field }),
    )
}

fn rejection(code: &str, message: String, details: Value) -> HarnessCommandRejection {
    HarnessCommandRejection::InvalidCommand {
        error: Box::new(ProtocolError {
            code: code.to_string(),
            message,
            retryable: false,
            details,
        }),
    }
}

#[derive(Clone, Debug, Serialize, PartialEq)]
pub(crate) struct Inspection {
    pub(super) has_pending_model_input: bool,
    pub(super) protocol_version: u8,
    pub(super) status: SessionStatus,
    pub(super) active_turn_id: Option<String>,
    pub(super) last_turn_id: Option<String>,
    pub(super) pending_actions: Vec<PendingActionInspection>,
    pub(super) message_count: usize,
    pub(super) context_revision: u64,
    pub(super) tool_catalog_revision: u64,
    pub(super) last_input_id: u64,
    /// Tokens of the committed replies and successful compactions; absent
    /// until one reports usage.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) token_usage: Option<CommittedTokenUsage>,
    /// Input plus output tokens of the latest committed reply: the size the
    /// compaction check compares with its threshold. Absent when there is no
    /// measurement: before the first reply, after a reply without usage or
    /// reporting no input, after a compaction, or after a change of model
    /// facts, of the compaction model's window or of image delivery.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) context_tokens: Option<u64>,
    /// Tokens of the current or latest Turn's committed replies and of the
    /// automatic compactions inside it; absent until that Turn reports usage.
    /// A compaction between Turns counts only in `token_usage`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) turn_token_usage: Option<CommittedTokenUsage>,
    /// The keys of the live instructions a Runtime set, sorted; absent when
    /// none is live.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(super) instruction_keys: Vec<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum HarnessConfigurationChange {
    SystemInstructions { value: String },
    Settings { value: Box<HarnessSettings> },
    Capabilities { value: HarnessCapabilitySet },
    SkillCatalogFingerprint { value: String },
    Plugins { value: Vec<PluginContextDefinition> },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum HarnessCommand {
    ApprovalCompleted {
        action_id: String,
        outcome: ApprovalOutcome,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        reason: Option<String>,
    },
    ApprovalFailed {
        action_id: String,
        reason: ApprovalFailureReason,
    },
    AgentMessage {
        turn_id: String,
        message: crate::core::helpers::AgentMessageContext,
        mode: UserMessageMode,
    },
    UserMessage {
        turn_id: String,
        content: Vec<ContentBlock>,
        mode: UserMessageMode,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        output_type: Option<OutputType>,
    },
    ContextMessage {
        content: Vec<ContentBlock>,
    },
    ContextInput {
        turn_id: String,
        mode: UserMessageMode,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        content: Vec<ContentBlock>,
    },
    InstructionsUpsert {
        key: String,
        content: String,
    },
    InstructionsDelete {
        key: String,
    },
    Notification {
        notification: Notification,
    },
    Compact {
        extra_instructions: String,
    },
    Reconfigure {
        changes: Vec<HarnessConfigurationChange>,
    },
    CompletionModelInputResyncRequested {
        action_id: String,
    },
    CompletionSucceeded {
        action_id: String,
        result: CompletionResult,
    },
    CompletionFailed {
        action_id: String,
        error: ProtocolError,
    },
    HookCompleted {
        action_id: String,
        result: HookResult,
    },
    HookFailed {
        action_id: String,
        error: ProtocolError,
    },
    ToolSucceeded {
        action_id: String,
        call_id: String,
        result: ToolResult,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        duration_ms: Option<u64>,
    },
    ToolFailed {
        action_id: String,
        call_id: String,
        result: ToolResult,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        duration_ms: Option<u64>,
    },
    FilesystemSucceeded {
        action_id: String,
        result: FilesystemResult,
    },
    FilesystemFailed {
        action_id: String,
        error: ProtocolError,
    },
    FailTurn {
        expected_turn_id: String,
        action_id: String,
        error: ProtocolError,
    },
    Interrupt {
        expected_turn_id: String,
        #[serde(default)]
        reason: Option<String>,
    },
}

impl HarnessCommand {
    pub(crate) fn command_type(&self) -> &'static str {
        match self {
            Self::ApprovalCompleted { .. } => "approval_completed",
            Self::ApprovalFailed { .. } => "approval_failed",
            Self::UserMessage { .. } => "user_message",
            Self::AgentMessage { .. } => "agent_message",
            Self::ContextMessage { .. } => "context_message",
            Self::ContextInput { .. } => "context_input",
            Self::InstructionsUpsert { .. } => "instructions_upsert",
            Self::InstructionsDelete { .. } => "instructions_delete",
            Self::Notification { .. } => "notification",
            Self::Compact { .. } => "compact",
            Self::Reconfigure { .. } => "reconfigure",
            Self::CompletionModelInputResyncRequested { .. } => {
                "completion_model_input_resync_requested"
            }
            Self::CompletionSucceeded { .. } => "completion_succeeded",
            Self::CompletionFailed { .. } => "completion_failed",
            Self::HookCompleted { .. } => "hook_completed",
            Self::HookFailed { .. } => "hook_failed",
            Self::ToolSucceeded { .. } => "tool_succeeded",
            Self::ToolFailed { .. } => "tool_failed",
            Self::FilesystemSucceeded { .. } => "filesystem_succeeded",
            Self::FilesystemFailed { .. } => "filesystem_failed",
            Self::FailTurn { .. } => "fail_turn",
            Self::Interrupt { .. } => "interrupt",
        }
    }

    /// Every content block the command gives Core, in order.
    pub(crate) fn content_blocks(&self) -> Vec<&ContentBlock> {
        match self {
            Self::UserMessage { content, .. }
            | Self::ContextMessage { content }
            | Self::ContextInput { content, .. } => content.iter().collect(),
            Self::AgentMessage { message, .. } => match message {
                AgentMessageContext::Task { content, .. }
                | AgentMessageContext::Message { content, .. } => content.iter().collect(),
                AgentMessageContext::Result { .. } => Vec::new(),
            },
            Self::Notification { notification } => notification.content.iter().collect(),
            Self::CompletionSucceeded { result, .. } => result
                .parts
                .iter()
                .filter_map(|part| match part {
                    CompletionResultPart::Content(block) => Some(block),
                    CompletionResultPart::Semantic(_) => None,
                })
                .collect(),
            Self::HookCompleted { result, .. } => hook_result_content(result),
            Self::ToolSucceeded { result, .. } | Self::ToolFailed { result, .. } => {
                result.content().iter().collect()
            }
            Self::ApprovalCompleted { .. }
            | Self::ApprovalFailed { .. }
            | Self::InstructionsUpsert { .. }
            | Self::InstructionsDelete { .. }
            | Self::Compact { .. }
            | Self::Reconfigure { .. }
            | Self::CompletionModelInputResyncRequested { .. }
            | Self::CompletionFailed { .. }
            | Self::HookFailed { .. }
            | Self::FilesystemSucceeded { .. }
            | Self::FilesystemFailed { .. }
            | Self::FailTurn { .. }
            | Self::Interrupt { .. } => Vec::new(),
        }
    }

    pub(crate) fn correlated_action_id(&self) -> Option<&str> {
        match self {
            Self::ApprovalCompleted { action_id, .. }
            | Self::ApprovalFailed { action_id, .. }
            | Self::CompletionModelInputResyncRequested { action_id }
            | Self::CompletionSucceeded { action_id, .. }
            | Self::CompletionFailed { action_id, .. }
            | Self::HookCompleted { action_id, .. }
            | Self::HookFailed { action_id, .. }
            | Self::ToolSucceeded { action_id, .. }
            | Self::ToolFailed { action_id, .. }
            | Self::FilesystemSucceeded { action_id, .. }
            | Self::FilesystemFailed { action_id, .. }
            | Self::FailTurn { action_id, .. } => Some(action_id),
            Self::UserMessage { .. }
            | Self::AgentMessage { .. }
            | Self::ContextMessage { .. }
            | Self::ContextInput { .. }
            | Self::InstructionsUpsert { .. }
            | Self::InstructionsDelete { .. }
            | Self::Notification { .. }
            | Self::Compact { .. }
            | Self::Reconfigure { .. }
            | Self::Interrupt { .. } => None,
        }
    }
}

fn hook_result_content(result: &HookResult) -> Vec<&ContentBlock> {
    let content = match result {
        HookResult::PreAgentTurn(
            PreAgentTurnOutput::Continue {
                user_content: content,
            }
            | PreAgentTurnOutput::Skip { reason: content },
        )
        | HookResult::PreLlmCall(PreLlmCallOutput::Skip { reason: content })
        | HookResult::PostLlmCall(
            CompletionHookOutput::Retry { feedback: content }
            | CompletionHookOutput::Reject { reason: content }
            | CompletionHookOutput::Accept {
                acceptance: AgentCompletionAcceptance::ReplaceAssistantContent { content },
            },
        )
        | HookResult::PostAgentTurn(
            CompletionHookOutput::Retry { feedback: content }
            | CompletionHookOutput::Reject { reason: content }
            | CompletionHookOutput::Accept {
                acceptance: AgentCompletionAcceptance::ReplaceAssistantContent { content },
            },
        )
        | HookResult::PreToolCall(PreToolCallOutput::Skip { reason: content }) => content,
        HookResult::PostToolCall { tool_result } => tool_result.content(),
        HookResult::PostCompaction(_)
        | HookResult::PreLlmCall(PreLlmCallOutput::Continue)
        | HookResult::PostLlmCall(CompletionHookOutput::Accept {
            acceptance: AgentCompletionAcceptance::Candidate,
        })
        | HookResult::PostAgentTurn(CompletionHookOutput::Accept {
            acceptance: AgentCompletionAcceptance::Candidate,
        })
        | HookResult::PreToolCall(PreToolCallOutput::Continue { .. }) => return Vec::new(),
    };
    content.iter().collect()
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum FilesystemResult {
    Write { model_path: String },
}

#[derive(Clone, Copy, Debug, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SessionStatus {
    Idle,
    Running,
    Compacting,
    Completed,
    Failed,
}

#[derive(Clone, Copy, Debug, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum PendingCompletionPurpose {
    Agent,
    Compaction,
}

#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum PendingActionInspection {
    Approval {
        action_id: String,
        call_id: String,
        grant_key: String,
    },
    Completion {
        purpose: PendingCompletionPurpose,
        action_id: String,
    },
    RuntimeBuiltinToolCall {
        action_id: String,
        call_id: String,
        name: crate::core::tools::external::RuntimeBuiltinToolName,
    },
    ProvidedToolCall {
        action_id: String,
        call_id: String,
        group_name: String,
        tool_name: String,
    },
    HookCall {
        action_id: String,
        hook: HookPoint,
        hook_binding_ids: Vec<String>,
    },
    Filesystem {
        action_id: String,
        operation: PendingFilesystemOperationInspection,
    },
}

#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum PendingFilesystemOperationInspection {
    Write { workspace_path: String },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum Turn {
    Idle,
    Compacting {
        trigger: CompactionTrigger,
    },
    Running {
        turn_id: String,
    },
    Completed {
        turn_id: String,
        output: Vec<ContentBlock>,
    },
    Interrupted {
        turn_id: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        reason: Option<String>,
    },
    Failed {
        turn_id: String,
        error: ProtocolError,
    },
}

pub(crate) fn configuration_update(
    changes: Vec<HarnessConfigurationChange>,
) -> Result<HarnessConfigUpdate, String> {
    if changes.is_empty() {
        return Err("reconfigure changes must not be empty".to_string());
    }
    let mut update = HarnessConfigUpdate::default();
    let mut seen = HashSet::new();
    for change in changes {
        let kind = match &change {
            HarnessConfigurationChange::SystemInstructions { .. } => "system_instructions",
            HarnessConfigurationChange::Settings { .. } => "settings",
            HarnessConfigurationChange::Capabilities { .. } => "capabilities",
            HarnessConfigurationChange::SkillCatalogFingerprint { .. } => {
                "skill_catalog_fingerprint"
            }
            HarnessConfigurationChange::Plugins { .. } => "plugins",
        };
        if !seen.insert(kind) {
            return Err(format!("duplicate reconfigure change {kind:?}"));
        }
        match change {
            HarnessConfigurationChange::SystemInstructions { value } => {
                update.system_instructions = Some(value);
            }
            HarnessConfigurationChange::Settings { value } => update.settings = Some(*value),
            HarnessConfigurationChange::Capabilities { value } => {
                update.capabilities = Some(value);
            }
            HarnessConfigurationChange::SkillCatalogFingerprint { value } => {
                update.skill_catalog_fingerprint = Some(value);
            }
            HarnessConfigurationChange::Plugins { value } => update.plugins = Some(value),
        }
    }
    Ok(update)
}
