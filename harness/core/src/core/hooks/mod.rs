use serde::Deserialize;
use serde::Serialize;
use serde_json::Value;

mod invalid_arguments;
mod result_consistency;
mod tool_identity;

pub(crate) use invalid_arguments::{
    INVALID_PRE_TOOL_CALL_ARGUMENTS_CODE, invalid_pre_tool_call_arguments,
    invalid_pre_tool_call_arguments_message,
};
#[cfg(feature = "python-binding")]
pub(crate) use result_consistency::post_tool_call_result_inconsistency;
pub(crate) use result_consistency::post_tool_call_warning;
pub(crate) use tool_identity::{HookToolKey, HookToolTarget};

use crate::core::error::CoreError;
use crate::core::tools::external::HookToolCall;
use crate::core::tools::result::model_visible_content_block;
use crate::core::wire::completion::{AgentCompletionAcceptance, CompletionCandidate};
use crate::core::wire::content::{ContentBlock, text_content, validate_non_empty_content};
use crate::core::wire::tool::{ProtocolError, StructuredContent, ToolResult};
use crate::core::wire::user_message::TurnInputKind;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
pub(crate) enum HookPoint {
    PreAgentTurn,
    PreLlmCall,
    PostCompaction,
    PostLlmCall,
    PostAgentTurn,
    PreToolCall,
    PostToolCall,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum PreAgentTurnOutput {
    Continue { user_content: Vec<ContentBlock> },
    Skip { reason: Vec<ContentBlock> },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum PreLlmCallOutput {
    Continue,
    Skip {
        #[serde(default)]
        reason: Vec<ContentBlock>,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum CompletionHookOutput {
    Accept {
        acceptance: AgentCompletionAcceptance,
    },
    Retry {
        feedback: Vec<ContentBlock>,
    },
    Reject {
        reason: Vec<ContentBlock>,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum PreToolCallOutput {
    Continue {
        effective_arguments: serde_json::Value,
    },
    Skip {
        reason: Vec<ContentBlock>,
    },
}

#[allow(clippy::large_enum_variant)]
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "hook", content = "input", rename_all = "snake_case")]
pub(crate) enum HookCall {
    PreAgentTurn {
        /// The user's message; empty for a Turn that starts without one, on context.
        user_content: Vec<ContentBlock>,
        /// Omitted for a user's message.
        #[serde(default, skip_serializing_if = "TurnInputKind::is_user")]
        input_kind: TurnInputKind,
        /// Read-only: the context that reaches the model at the Turn's start, as the model
        /// reads it, in order. Omitted when empty.
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        context_messages: Vec<HookContextMessage>,
    },
    PreLlmCall,
    PostCompaction(PostCompactionInput),
    PostLlmCall {
        candidate: CompletionCandidate,
        /// Read-only: how full the model's context is with the reply. Core always sets
        /// it; it is optional on the wire only so that an Action an earlier release
        /// dispatched, before Core measured it, still decodes.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        context: Option<HookContextUsage>,
    },
    PostAgentTurn {
        candidate: CompletionCandidate,
        /// Read-only: as for `PostLlmCall`.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        context: Option<HookContextUsage>,
    },
    PreToolCall {
        tool_call: HookToolCall,
    },
    PostToolCall {
        tool_call: HookToolCall,
        tool_result: ToolResult,
        /// Host time between the step that dispatched the tool Action and the
        /// step that applied its result; 0 when Host time went backwards.
        duration_ms: u64,
    },
}

/// How full the agent model's context is with a reply, for the hooks that read the
/// reply, against the limits the compaction check decides with.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct HookContextUsage {
    /// The input plus output tokens the provider reported for the reply. Omitted when
    /// its usage is missing or reports no input.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) tokens: Option<u64>,
    /// The agent model's context window.
    pub(crate) context_window: u64,
    /// The size at which automatic compaction starts. Omitted when it is off.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) compaction_threshold: Option<u64>,
    /// What fills `tokens`, by category, in a fixed order: the input tokens split by each
    /// category's share of the request's measured bytes, the output tokens to the
    /// conversation, so the categories sum to `tokens`. Categories with no tokens are
    /// left out; empty when `tokens` is unknown.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub(crate) categories: Vec<HookContextCategory>,
}

/// One category of what fills the model's context, and its tokens.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct HookContextCategory {
    pub(crate) id: ContextCategoryId,
    pub(crate) tokens: u64,
}

/// What a part of the model's context is. Hook invocations read an id they
/// don't know as unknown, so a later Core can add one.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ContextCategoryId {
    /// The system prompt and the instructions.
    System,
    /// The definitions of the tools the model can call.
    Tools,
    /// What the `skill` tool returned.
    Skills,
    /// What the other tools returned.
    ToolResults,
    /// The summary a compaction left in place of the history.
    CompactionSummary,
    /// The messages of the user and the model, and the context injected between them.
    Conversation,
}

/// One message of context a `pre_agent_turn` hook reads, as the model reads it.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct HookContextMessage {
    pub(crate) content: Vec<ContentBlock>,
    #[serde(skip)]
    pub(crate) unknown: crate::core::wire::message::UnknownFields,
}

impl HookCall {
    pub(crate) fn point(&self) -> HookPoint {
        match self {
            Self::PreAgentTurn { .. } => HookPoint::PreAgentTurn,
            Self::PreLlmCall => HookPoint::PreLlmCall,
            Self::PostCompaction(_) => HookPoint::PostCompaction,
            Self::PostLlmCall { .. } => HookPoint::PostLlmCall,
            Self::PostAgentTurn { .. } => HookPoint::PostAgentTurn,
            Self::PreToolCall { .. } => HookPoint::PreToolCall,
            Self::PostToolCall { .. } => HookPoint::PostToolCall,
        }
    }
}

#[allow(clippy::large_enum_variant)]
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "hook", content = "output", rename_all = "snake_case")]
pub(crate) enum HookResult {
    PreAgentTurn(PreAgentTurnOutput),
    PreLlmCall(PreLlmCallOutput),
    PostCompaction(PostCompactionOutput),
    PostLlmCall(CompletionHookOutput),
    PostAgentTurn(CompletionHookOutput),
    PreToolCall(PreToolCallOutput),
    PostToolCall { tool_result: ToolResult },
}

impl HookResult {
    pub(crate) fn point(&self) -> HookPoint {
        match self {
            Self::PreAgentTurn(_) => HookPoint::PreAgentTurn,
            Self::PreLlmCall(_) => HookPoint::PreLlmCall,
            Self::PostCompaction(_) => HookPoint::PostCompaction,
            Self::PostLlmCall(_) => HookPoint::PostLlmCall,
            Self::PostAgentTurn(_) => HookPoint::PostAgentTurn,
            Self::PreToolCall(_) => HookPoint::PreToolCall,
            Self::PostToolCall { .. } => HookPoint::PostToolCall,
        }
    }
}

pub(crate) fn hook_action_id(subject_action_id: &str, point: HookPoint) -> String {
    let suffix = match point {
        HookPoint::PreAgentTurn => "pre_agent_turn",
        HookPoint::PreLlmCall => "pre_llm_call",
        HookPoint::PostCompaction => "post_compaction",
        HookPoint::PostLlmCall => "post_llm_call",
        HookPoint::PostAgentTurn => "post_agent_turn",
        HookPoint::PreToolCall => "pre_tool_call",
        HookPoint::PostToolCall => "post_tool_call",
    };
    crate::core::action_id::hook(subject_action_id, suffix)
}

/// The reason is the result's content and, when it has model-visible text,
/// also the error message: a program calling the tool sees only the message
/// of the error it catches, and the reason must reach the model on both paths.
pub(crate) fn skipped_tool_result(reason: Vec<ContentBlock>) -> Result<ToolResult, CoreError> {
    validate_non_empty_content(&reason, "pre-tool hook skip reason")?;
    let message = skip_reason_text(&reason)
        .unwrap_or_else(|| "Tool execution was skipped by Runtime policy.".to_string());
    Ok(ToolResult::Failure {
        content: reason,
        structured_content: StructuredContent::Absent,
        meta: None,
        error: ProtocolError {
            code: "tool_skipped".to_string(),
            message,
            retryable: false,
            details: Value::Null,
        },
    })
}

fn skip_reason_text(reason: &[ContentBlock]) -> Option<String> {
    let text = reason
        .iter()
        .filter(|block| matches!(block.block(), rmcp::model::ContentBlock::Text(_)))
        .filter_map(|block| match model_visible_content_block(block.clone()) {
            Some(block) => block.block().as_text().map(|content| content.text.clone()),
            _ => None,
        })
        .collect::<Vec<_>>()
        .join("\n");
    (!text.trim().is_empty()).then_some(text)
}

pub(crate) fn hook_failure_tool_result(error: ProtocolError) -> ToolResult {
    ToolResult::Failure {
        content: text_content(error.message.clone()),
        structured_content: StructuredContent::Absent,
        meta: None,
        error,
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum PostCompactionOutput {
    Continue { additions: Vec<Option<String>> },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct PostCompactionInput {
    pub compaction_threshold: Option<u64>,
    pub compaction_id: String,
    pub trigger: crate::core::features::compaction::CompactionTrigger,
    pub attempt: u32,
    pub summary: String,
    pub tokens_before: u64,
    pub tokens_after: u64,
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct PendingPostCompaction {
    pub input: PostCompactionInput,
    pub bindings: Vec<String>,
    pub usage: Option<crate::core::wire::completion::TokenUsage>,
    pub summary_action_id: String,
    /// The fields a newer build wrote on this hook, on its input, and on the
    /// turn state that carries it; all three live and end with the hook.
    pub unknown: crate::core::wire::message::UnknownFields,
    pub input_unknown: crate::core::wire::message::UnknownFields,
    pub state_unknown: crate::core::wire::message::UnknownFields,
}

impl PendingPostCompaction {
    pub(crate) fn id(&self) -> String {
        hook_action_id(&self.input.compaction_id, HookPoint::PostCompaction)
    }

    pub(crate) fn action(&self, turn_id: Option<&str>) -> crate::core::step_protocol::Action {
        crate::core::step_protocol::Action::Hook {
            effect_id: self.id(),
            turn_id: turn_id.unwrap_or_default().to_owned(),
            hook_binding_ids: self.bindings.clone(),
            call: HookCall::PostCompaction(self.input.clone()),
        }
    }
}
