use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::{Map, Value};

use super::CheckpointContent;
use crate::core::wire::message::UnknownFields;
use crate::core::wire::tool::{ProtocolError, StructuredContent, ToolResult, ToolResultUnknown};

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(in crate::core::checkpoint::v1) struct CheckpointProtocolError {
    code: String,
    message: String,
    retryable: bool,
    #[serde(default)]
    details: Value,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointProtocolError {
    pub(in crate::core::checkpoint::v1) fn capture(
        error: &ProtocolError,
        kept: &UnknownFields,
    ) -> Self {
        Self {
            code: error.code.clone(),
            message: error.message.clone(),
            retryable: error.retryable,
            details: error.details.clone(),
            unknown: kept.clone(),
        }
    }

    pub(in crate::core::checkpoint::v1) fn restore(self) -> (ProtocolError, UnknownFields) {
        (
            ProtocolError {
                code: self.code,
                message: self.message,
                retryable: self.retryable,
                details: self.details,
            },
            self.unknown,
        )
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub(in crate::core::checkpoint::v1) enum CheckpointStructuredContent {
    #[default]
    Absent,
    Present(Value),
}

impl CheckpointStructuredContent {
    fn capture(content: &StructuredContent) -> Self {
        match content {
            StructuredContent::Absent => Self::Absent,
            StructuredContent::Present(value) => Self::Present(value.clone()),
        }
    }

    fn restore(self) -> StructuredContent {
        match self {
            Self::Absent => StructuredContent::Absent,
            Self::Present(value) => StructuredContent::Present(value),
        }
    }

    fn is_absent(&self) -> bool {
        matches!(self, Self::Absent)
    }
}

impl Serialize for CheckpointStructuredContent {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        match self {
            Self::Absent => serializer.serialize_none(),
            Self::Present(value) => value.serialize(serializer),
        }
    }
}

impl<'de> Deserialize<'de> for CheckpointStructuredContent {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        Value::deserialize(deserializer).map(Self::Present)
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(in crate::core::checkpoint::v1) enum CheckpointToolResult {
    Success {
        #[serde(default)]
        content: CheckpointContent,
        #[serde(
            default,
            skip_serializing_if = "CheckpointStructuredContent::is_absent"
        )]
        structured_content: CheckpointStructuredContent,
        #[serde(default, rename = "_meta", skip_serializing_if = "Option::is_none")]
        meta: Option<Map<String, Value>>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Failure {
        #[serde(default)]
        content: CheckpointContent,
        #[serde(
            default,
            skip_serializing_if = "CheckpointStructuredContent::is_absent"
        )]
        structured_content: CheckpointStructuredContent,
        #[serde(default, rename = "_meta", skip_serializing_if = "Option::is_none")]
        meta: Option<Map<String, Value>>,
        error: CheckpointProtocolError,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointToolResult {
    pub(in crate::core::checkpoint::v1) fn capture(
        result: &ToolResult,
        kept: &ToolResultUnknown,
    ) -> Self {
        match result {
            ToolResult::Success {
                content,
                structured_content,
                meta,
            } => Self::Success {
                content: CheckpointContent::capture(content),
                structured_content: CheckpointStructuredContent::capture(structured_content),
                meta: meta.clone(),
                unknown: kept.result.clone(),
            },
            ToolResult::Failure {
                content,
                structured_content,
                meta,
                error,
            } => Self::Failure {
                content: CheckpointContent::capture(content),
                structured_content: CheckpointStructuredContent::capture(structured_content),
                meta: meta.clone(),
                error: CheckpointProtocolError::capture(error, &kept.error),
                unknown: kept.result.clone(),
            },
        }
    }

    /// `container` names the result in a refusal.
    pub(in crate::core::checkpoint::v1) fn restore(
        self,
        container: &str,
    ) -> Result<(ToolResult, ToolResultUnknown), String> {
        Ok(match self {
            Self::Success {
                content,
                structured_content,
                meta,
                unknown,
            } => (
                ToolResult::Success {
                    content: content.restore(container)?,
                    structured_content: structured_content.restore(),
                    meta,
                },
                ToolResultUnknown {
                    result: unknown,
                    error: UnknownFields::new(),
                },
            ),
            Self::Failure {
                content,
                structured_content,
                meta,
                error,
                unknown,
            } => {
                let (error, error_unknown) = error.restore();
                (
                    ToolResult::Failure {
                        content: content.restore(container)?,
                        structured_content: structured_content.restore(),
                        meta,
                        error,
                    },
                    ToolResultUnknown {
                        result: unknown,
                        error: error_unknown,
                    },
                )
            }
        })
    }
}
