use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::core::helpers::{AgentResultError, AgentResultTermination, AgentStopReason};
use crate::core::step_protocol::TurnStopReason;
use crate::core::wire::message::UnknownFields;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "outcome", rename_all = "snake_case")]
pub(super) enum CheckpointAgentResultTermination {
    Completed {
        #[serde(default)]
        output: Value,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        stop_reason: Option<CheckpointAgentResultStopReason>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Failed {
        error: CheckpointAgentResultError,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Cancelled {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        reason: Option<String>,
        #[serde(default, skip_serializing_if = "Value::is_null")]
        output: Value,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointAgentResultTermination {
    pub(super) fn capture(termination: &AgentResultTermination) -> Self {
        match termination {
            AgentResultTermination::Completed {
                output,
                stop_reason,
                unknown,
            } => Self::Completed {
                output: output.clone(),
                stop_reason: stop_reason
                    .as_ref()
                    .map(CheckpointAgentResultStopReason::capture),
                unknown: unknown.clone(),
            },
            AgentResultTermination::Failed {
                error,
                unknown,
                error_unknown,
            } => Self::Failed {
                error: CheckpointAgentResultError::capture(error, error_unknown),
                unknown: unknown.clone(),
            },
            AgentResultTermination::Cancelled {
                reason,
                output,
                unknown,
            } => Self::Cancelled {
                reason: reason.clone(),
                output: output.clone(),
                unknown: unknown.clone(),
            },
        }
    }

    pub(super) fn restore(self) -> AgentResultTermination {
        match self {
            Self::Completed {
                output,
                stop_reason,
                unknown,
            } => AgentResultTermination::Completed {
                output,
                stop_reason: stop_reason.map(CheckpointAgentResultStopReason::restore),
                unknown,
            },
            Self::Failed { error, unknown } => {
                let (error, error_unknown) = error.restore();
                AgentResultTermination::Failed {
                    error,
                    unknown,
                    error_unknown,
                }
            }
            Self::Cancelled {
                reason,
                output,
                unknown,
            } => AgentResultTermination::Cancelled {
                reason,
                output,
                unknown,
            },
        }
    }
}

/// A stop reason is either one this build knows or a raw string kept as the newer build wrote it.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(untagged)]
pub(super) enum CheckpointAgentResultStopReason {
    Known(CheckpointKnownStopReason),
    Raw(String),
}

impl CheckpointAgentResultStopReason {
    fn capture(stop_reason: &AgentStopReason) -> Self {
        match stop_reason {
            AgentStopReason::Known(reason) => {
                Self::Known(CheckpointKnownStopReason::capture(*reason))
            }
            AgentStopReason::Raw(raw) => Self::Raw(raw.clone()),
        }
    }

    fn restore(self) -> AgentStopReason {
        match self {
            Self::Known(reason) => AgentStopReason::Known(reason.restore()),
            Self::Raw(raw) => AgentStopReason::Raw(raw),
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(super) enum CheckpointKnownStopReason {
    IterationLimit,
    Skipped,
    Rejected,
    OutputLimit,
    RepeatedToolFailure,
}

impl CheckpointKnownStopReason {
    fn capture(stop_reason: TurnStopReason) -> Self {
        match stop_reason {
            TurnStopReason::IterationLimit => Self::IterationLimit,
            TurnStopReason::Skipped => Self::Skipped,
            TurnStopReason::Rejected => Self::Rejected,
            TurnStopReason::OutputLimit => Self::OutputLimit,
            TurnStopReason::RepeatedToolFailure => Self::RepeatedToolFailure,
        }
    }

    fn restore(self) -> TurnStopReason {
        match self {
            Self::IterationLimit => TurnStopReason::IterationLimit,
            Self::Skipped => TurnStopReason::Skipped,
            Self::Rejected => TurnStopReason::Rejected,
            Self::OutputLimit => TurnStopReason::OutputLimit,
            Self::RepeatedToolFailure => TurnStopReason::RepeatedToolFailure,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(super) struct CheckpointAgentResultError {
    message: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    code: Option<String>,
    #[serde(default)]
    details: Value,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointAgentResultError {
    fn capture(error: &AgentResultError, kept: &UnknownFields) -> Self {
        Self {
            message: error.message.clone(),
            code: error.code.clone(),
            details: error.details.clone(),
            unknown: kept.clone(),
        }
    }

    fn restore(self) -> (AgentResultError, UnknownFields) {
        (
            AgentResultError {
                message: self.message,
                code: self.code,
                details: self.details,
            },
            self.unknown,
        )
    }
}
