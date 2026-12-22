use serde::Deserialize;
use serde::Serialize;
use serde_json::Value;

use crate::core::features::compaction::CompactionTrigger;
use crate::core::features::notifications::Notification;
use crate::core::step_protocol::Action;
use crate::core::tools::external::ExternalTool;
use crate::core::wire::completion::{CompletionCandidate, TokenUsage};
use crate::core::wire::content::ContentBlock;
use crate::core::wire::tool::{ProtocolError, ToolResult};
use crate::core::wire::user_message::TurnInputKind;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum TurnStopReason {
    IterationLimit,
    /// A `pre_agent_turn` or `pre_llm_call` hook skipped the work; the Turn's output is the hook's reason.
    Skipped,
    /// A `post_llm_call` or `post_agent_turn` hook rejected the reply; the Turn's output is the hook's reason.
    Rejected,
    /// The model's final reply stopped at the output limit (`finish_reason` `length`), and
    /// output-limit recovery was off, out of retries, or at the Turn's last iteration; the Turn's
    /// output is the cut-off reply, or a hook's replacement of it.
    OutputLimit,
    /// The newest tool calls failed the same call the same way as many times in a row as
    /// `settings.turn.max_identical_tool_failures` allows; the Turn's output is a fixed message
    /// that asks the user for a new message.
    RepeatedToolFailure,
}

/// What one Core feature function produced: actions for the Runtime to run and
/// the observations describing what happened, both in emission order.
///
/// Feature functions return this instead of pushing into a shared
/// `&mut Vec<Observation>`, so emission order is visible at the call site and
/// each function is testable without constructing a whole `HarnessState`.
#[derive(Clone, Debug, Default, PartialEq)]
pub(crate) struct Outcome {
    pub actions: Vec<Action>,
    pub observations: Vec<Observation>,
}

impl Outcome {
    /// The command was accepted and produced no action.
    pub(crate) fn quiet() -> Self {
        Self::default()
    }

    pub(crate) fn action(action: Action) -> Self {
        Self {
            actions: vec![action],
            ..Self::default()
        }
    }

    pub(crate) fn actions(actions: Vec<Action>) -> Self {
        Self {
            actions,
            ..Self::default()
        }
    }

    pub(crate) fn observe(&mut self, observation: Observation) {
        self.observations.push(observation);
    }

    /// Folds a callee's outcome into this one, keeping emission order: whatever
    /// this outcome already observed happened before the callee ran.
    pub(crate) fn absorb(&mut self, other: Self) {
        self.actions.extend(other.actions);
        self.observations.extend(other.observations);
    }

    /// Same as `absorb`, for the common tail-call shape where the callee's
    /// outcome becomes this function's result.
    pub(crate) fn after(mut self, other: Self) -> Self {
        self.absorb(other);
        self
    }
}

#[cfg(test)]
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct AcceptedToolResult {
    pub turn_id: String,
    pub action_id: String,
    pub operation_id: String,
    pub result: ToolResult,
}

/// One command's worth of Core output, handed to `HarnessSession`.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct Transition {
    pub effects: Vec<Action>,
    pub observations: Vec<Observation>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum CandidateDiscardCause {
    Failure { error: ProtocolError },
    Skipped,
    Retry,
    Rejected,
    Steer,
    Interrupt,
}

/// How the input a `pre_agent_turn` hook held ends.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum TurnInputOutcome {
    /// The hook passed the input on, as received or rewritten: Core keeps it, and the
    /// steering taken while the hook held it, from now on.
    Committed,
    /// The Turn ended while the hook held the input, so no model call read it.
    Discarded { cause: TurnInputDiscardCause },
}

/// Why a Turn ended while its `pre_agent_turn` hook held its input.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum TurnInputDiscardCause {
    /// The hook skipped the Turn.
    Skipped,
    /// The hook failed, or the Runtime failed the Turn.
    Failure,
    /// The Turn was interrupted.
    Interrupt,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ActionAbandonedCause {
    Steer,
    Interrupt,
    RuntimeFailure,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ToolDiscoveryKind {
    BestMatch,
    Details,
    AllConnectorCapabilities,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct ToolDiscoverySummary {
    pub kind: ToolDiscoveryKind,
    pub tool_count: usize,
    pub connector_notice_count: usize,
    pub group_namespaces: Vec<String>,
}

/// What a warning is about. Warnings report a degraded but handled situation;
/// the session continues.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum WarningCode {
    /// The provider refused a request as too long. Core counts requests as
    /// larger from now on and makes room.
    RequestTooLong,
    /// The summary was cut off twice and is kept truncated.
    CompactionSummaryCutOff,
    /// Items after the summary did not fit and are shown reduced.
    CompactionInputsReduced,
    /// Post-tool-call hooks turned a tool result whose `content` held its
    /// `structured_content` into one whose `content` does not. Core uses the
    /// result as returned.
    PostToolCallResultInconsistent,
    /// An addition was skipped because the shared hook budget ran out.
    PostCompactionContextSkipped,
    /// The hook failed or its additions were invalid; the rebuilt history is kept.
    PostCompactionHookFailed,
    /// Pre-tool-call hooks returned arguments that do not satisfy the tool's
    /// input schema. The call fails without running.
    PreToolCallArgumentsInvalid,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum Observation {
    TurnStarted {
        turn_id: String,
        /// The Turn's input: the user's message, or the context that started it, which is
        /// empty when notifications are the Turn's only input.
        content: Vec<ContentBlock>,
        /// Omitted for a user's message.
        #[serde(default, skip_serializing_if = "TurnInputKind::is_user")]
        input_kind: TurnInputKind,
    },
    /// How the input the Turn's `pre_agent_turn` hook held ends, said once. Only a Turn that
    /// started with that hook's Action has it: committed when the hook passes the input on,
    /// or discarded, right before the Turn's end, when the Turn ends while the hook holds it.
    TurnInputSettled {
        turn_id: String,
        outcome: TurnInputOutcome,
        /// The Turn's message as the hook received it: empty for a Turn started by context.
        content: Vec<ContentBlock>,
        /// Each steer the hook held with the message, in the order Core took them. Omitted
        /// when empty.
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        steering: Vec<Vec<ContentBlock>>,
    },
    TurnSteeringReceived {
        turn_id: String,
        content: Vec<ContentBlock>,
    },
    TurnSteered {
        turn_id: String,
        content: Vec<ContentBlock>,
    },
    NotificationReceived {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        turn_id: Option<String>,
        notification: Notification,
    },
    NotificationDelivered {
        turn_id: String,
        notification: Notification,
    },
    AgentCompletionCandidateDiscarded {
        turn_id: String,
        action_id: String,
        cause: CandidateDiscardCause,
    },
    AssistantMessageCommitted {
        turn_id: String,
        action_id: String,
        candidate: CompletionCandidate,
    },
    ToolExecutionStarted {
        turn_id: String,
        call_id: String,
        /// Core runs this tool itself (`run_typescript`, `search_tool_functions`):
        /// no tool call Action reaches the Runtime for it. Omitted when false.
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        executed_by_core: bool,
    },
    ToolExecutionFinished {
        turn_id: String,
        call_id: String,
        result: ToolResult,
    },
    ContextCompacted {
        turn_id: Option<String>,
        action_id: String,
        compaction_id: String,
        attempt: u32,
        trigger: CompactionTrigger,
        summary: String,
        usage: Option<TokenUsage>,
    },
    ContextCompactionFailed {
        turn_id: Option<String>,
        action_id: String,
        compaction_id: String,
        attempt: u32,
        trigger: CompactionTrigger,
        error: ProtocolError,
    },
    Warning {
        /// Null for a warning outside a turn, such as from a between-turn
        /// compaction.
        turn_id: Option<String>,
        code: WarningCode,
        message: String,
        details: Value,
    },
    TurnFailed {
        turn_id: String,
        error: ProtocolError,
    },
    TurnCompleted {
        turn_id: String,
        output: Vec<ContentBlock>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        stop_reason: Option<TurnStopReason>,
    },
    TurnInterrupted {
        turn_id: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        reason: Option<String>,
        /// The content of the latest assistant message of the interrupted Turn.
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        output: Vec<ContentBlock>,
    },
    ToolResultCommitted {
        turn_id: String,
        action_id: String,
        call_id: String,
        call: ExternalTool,
        result: ToolResult,
        /// How long the tool ran: from the step that sent its Action to the step
        /// that received its result. Absent when no tool ran, or when its send
        /// time is unknown.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        duration_ms: Option<u64>,
    },
    ToolDiscoveryFinished {
        turn_id: String,
        call_id: String,
        summary: ToolDiscoverySummary,
    },
    LargeOutputSerialized {
        turn_id: String,
        call_id: String,
        tool_name: String,
        serialized_char_count: usize,
    },
    ActionAbandoned {
        turn_id: String,
        action_id: String,
        cause: ActionAbandonedCause,
    },
}
