use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use super::content::into_blocks;
use crate::core::wire::content::CheckpointContentBlock;
use crate::core::wire::message::{
    AssistantPart, AssistantRole, AssistantSemanticPart, CandidateMessage, Message,
    ReasoningContent, ToolArguments, ToolOutcome, UnknownFields,
};

// Each object with a tag keeps its own unknown fields in its variant (flatten on the variant):
// a flatten on the enum field would leak the tag's variant fields (ADR 0044).

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(in crate::core::checkpoint::v1) enum CheckpointToolArguments {
    Json {
        raw: String,
        value: Value,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    InvalidJson {
        raw: String,
        error: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointToolArguments {
    fn capture(arguments: &ToolArguments) -> Self {
        match arguments {
            ToolArguments::Json {
                raw,
                value,
                unknown,
            } => Self::Json {
                raw: raw.clone(),
                value: value.clone(),
                unknown: unknown.clone(),
            },
            ToolArguments::InvalidJson {
                raw,
                error,
                unknown,
            } => Self::InvalidJson {
                raw: raw.clone(),
                error: error.clone(),
                unknown: unknown.clone(),
            },
        }
    }

    fn restore(self) -> ToolArguments {
        match self {
            Self::Json {
                raw,
                value,
                unknown,
            } => ToolArguments::Json {
                raw,
                value,
                unknown,
            },
            Self::InvalidJson {
                raw,
                error,
                unknown,
            } => ToolArguments::InvalidJson {
                raw,
                error,
                unknown,
            },
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(in crate::core::checkpoint::v1) enum CheckpointReasoningContent {
    Text {
        text: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Summary {
        text: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Redacted {
        data: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointReasoningContent {
    fn capture(content: &ReasoningContent) -> Self {
        match content {
            ReasoningContent::Text { text, unknown } => Self::Text {
                text: text.clone(),
                unknown: unknown.clone(),
            },
            ReasoningContent::Summary { text, unknown } => Self::Summary {
                text: text.clone(),
                unknown: unknown.clone(),
            },
            ReasoningContent::Redacted { data, unknown } => Self::Redacted {
                data: data.clone(),
                unknown: unknown.clone(),
            },
        }
    }

    fn restore(self) -> ReasoningContent {
        match self {
            Self::Text { text, unknown } => ReasoningContent::Text { text, unknown },
            Self::Summary { text, unknown } => ReasoningContent::Summary { text, unknown },
            Self::Redacted { data, unknown } => ReasoningContent::Redacted { data, unknown },
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(in crate::core::checkpoint::v1) enum CheckpointAssistantSemanticPart {
    Reasoning {
        content: Vec<CheckpointReasoningContent>,
        #[serde(default, rename = "_meta", skip_serializing_if = "Option::is_none")]
        meta: Option<Map<String, Value>>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    ToolCall {
        id: String,
        name: String,
        arguments: CheckpointToolArguments,
        #[serde(default, rename = "_meta", skip_serializing_if = "Option::is_none")]
        meta: Option<Map<String, Value>>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointAssistantSemanticPart {
    fn capture(part: &AssistantSemanticPart) -> Self {
        match part {
            AssistantSemanticPart::Reasoning {
                content,
                meta,
                unknown,
            } => Self::Reasoning {
                content: content
                    .iter()
                    .map(CheckpointReasoningContent::capture)
                    .collect(),
                meta: meta.clone(),
                unknown: unknown.clone(),
            },
            AssistantSemanticPart::ToolCall {
                id,
                name,
                arguments,
                meta,
                unknown,
            } => Self::ToolCall {
                id: id.clone(),
                name: name.clone(),
                arguments: CheckpointToolArguments::capture(arguments),
                meta: meta.clone(),
                unknown: unknown.clone(),
            },
        }
    }

    fn restore(self) -> AssistantSemanticPart {
        match self {
            Self::Reasoning {
                content,
                meta,
                unknown,
            } => AssistantSemanticPart::Reasoning {
                content: content
                    .into_iter()
                    .map(CheckpointReasoningContent::restore)
                    .collect(),
                meta,
                unknown,
            },
            Self::ToolCall {
                id,
                name,
                arguments,
                meta,
                unknown,
            } => AssistantSemanticPart::ToolCall {
                id,
                name,
                arguments: arguments.restore(),
                meta,
                unknown,
            },
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(untagged)]
pub(in crate::core::checkpoint::v1) enum CheckpointAssistantPart {
    Content(CheckpointContentBlock),
    Semantic(CheckpointAssistantSemanticPart),
}

impl CheckpointAssistantPart {
    fn capture(part: &AssistantPart) -> Self {
        match part {
            AssistantPart::Content(block) => Self::Content(CheckpointContentBlock::capture(block)),
            AssistantPart::Semantic(part) => {
                Self::Semantic(CheckpointAssistantSemanticPart::capture(part))
            }
        }
    }

    fn restore(self) -> AssistantPart {
        match self {
            Self::Content(block) => AssistantPart::Content(block.into_block()),
            Self::Semantic(part) => AssistantPart::Semantic(part.restore()),
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum CheckpointAssistantRole {
    Assistant,
}

impl CheckpointAssistantRole {
    fn capture(role: &AssistantRole) -> Self {
        match role {
            AssistantRole::Assistant => Self::Assistant,
        }
    }

    fn restore(self) -> AssistantRole {
        match self {
            Self::Assistant => AssistantRole::Assistant,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(in crate::core::checkpoint::v1) struct CheckpointCandidateMessage {
    role: CheckpointAssistantRole,
    content: Vec<CheckpointAssistantPart>,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointCandidateMessage {
    pub(in crate::core::checkpoint::v1) fn capture(message: &CandidateMessage) -> Self {
        Self {
            role: CheckpointAssistantRole::capture(&message.role),
            content: message
                .content
                .iter()
                .map(CheckpointAssistantPart::capture)
                .collect(),
            unknown: message.unknown.clone(),
        }
    }

    pub(in crate::core::checkpoint::v1) fn restore(self) -> CandidateMessage {
        CandidateMessage {
            role: self.role.restore(),
            content: self
                .content
                .into_iter()
                .map(CheckpointAssistantPart::restore)
                .collect(),
            unknown: self.unknown,
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(in crate::core::checkpoint::v1) enum CheckpointToolOutcome {
    Success,
    Failure,
}

impl CheckpointToolOutcome {
    fn capture(outcome: &ToolOutcome) -> Self {
        match outcome {
            ToolOutcome::Success => Self::Success,
            ToolOutcome::Failure => Self::Failure,
        }
    }

    fn restore(self) -> ToolOutcome {
        match self {
            Self::Success => ToolOutcome::Success,
            Self::Failure => ToolOutcome::Failure,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "role", rename_all = "snake_case")]
pub(in crate::core::checkpoint::v1) enum CheckpointMessage {
    System {
        content: Vec<CheckpointContentBlock>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    User {
        content: Vec<CheckpointContentBlock>,
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        context: bool,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Assistant {
        content: Vec<CheckpointAssistantPart>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Tool {
        tool_call_id: String,
        name: String,
        outcome: CheckpointToolOutcome,
        content: Vec<CheckpointContentBlock>,
        #[serde(default, rename = "_meta", skip_serializing_if = "Option::is_none")]
        meta: Option<Map<String, Value>>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointMessage {
    pub(in crate::core::checkpoint::v1) fn capture(message: &Message) -> Self {
        match message {
            Message::System { content, unknown } => Self::System {
                content: content
                    .iter()
                    .map(CheckpointContentBlock::capture)
                    .collect(),
                unknown: unknown.clone(),
            },
            Message::User {
                content,
                context,
                unknown,
            } => Self::User {
                content: content
                    .iter()
                    .map(CheckpointContentBlock::capture)
                    .collect(),
                context: *context,
                unknown: unknown.clone(),
            },
            Message::Assistant { content, unknown } => Self::Assistant {
                content: content
                    .iter()
                    .map(CheckpointAssistantPart::capture)
                    .collect(),
                unknown: unknown.clone(),
            },
            Message::Tool {
                tool_call_id,
                name,
                outcome,
                content,
                meta,
                unknown,
            } => Self::Tool {
                tool_call_id: tool_call_id.clone(),
                name: name.clone(),
                outcome: CheckpointToolOutcome::capture(outcome),
                content: content
                    .iter()
                    .map(CheckpointContentBlock::capture)
                    .collect(),
                meta: meta.clone(),
                unknown: unknown.clone(),
            },
        }
    }

    pub(in crate::core::checkpoint::v1) fn restore(self) -> Message {
        match self {
            Self::System { content, unknown } => Message::System {
                content: into_blocks(content),
                unknown,
            },
            Self::User {
                content,
                context,
                unknown,
            } => Message::User {
                content: into_blocks(content),
                context,
                unknown,
            },
            Self::Assistant { content, unknown } => Message::Assistant {
                content: content
                    .into_iter()
                    .map(CheckpointAssistantPart::restore)
                    .collect(),
                unknown,
            },
            Self::Tool {
                tool_call_id,
                name,
                outcome,
                content,
                meta,
                unknown,
            } => Message::Tool {
                tool_call_id,
                name,
                outcome: outcome.restore(),
                content: into_blocks(content),
                meta,
                unknown,
            },
        }
    }
}
