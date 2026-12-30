use crate::core::error::CoreError;
use serde::Deserialize;
use serde::Serialize;
use serde_json::Value;
use serde_json::json;

use crate::core::wire::content::ContentBlock;
use crate::core::wire::content::text_content;
use crate::core::wire::content::{
    is_source_image, validate_image_sources, validate_non_empty_content,
};
use crate::core::wire::tool::ToolCall;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum ToolArguments {
    Json {
        raw: String,
        value: Value,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    InvalidJson {
        raw: String,
        error: String,
        #[serde(skip)]
        unknown: UnknownFields,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum ReasoningContent {
    Text {
        text: String,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    Summary {
        text: String,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    Redacted {
        data: String,
        #[serde(skip)]
        unknown: UnknownFields,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum AssistantSemanticPart {
    Reasoning {
        content: Vec<ReasoningContent>,
        #[serde(default, rename = "_meta", skip_serializing_if = "Option::is_none")]
        meta: Option<serde_json::Map<String, Value>>,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    ToolCall {
        id: String,
        name: String,
        arguments: ToolArguments,
        #[serde(default, rename = "_meta", skip_serializing_if = "Option::is_none")]
        meta: Option<serde_json::Map<String, Value>>,
        #[serde(skip)]
        unknown: UnknownFields,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(untagged)]
pub(crate) enum AssistantPart {
    Content(ContentBlock),
    Semantic(AssistantSemanticPart),
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum AssistantRole {
    Assistant,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct CandidateMessage {
    pub role: AssistantRole,
    pub content: Vec<AssistantPart>,
    #[serde(skip)]
    pub unknown: UnknownFields,
}

impl CandidateMessage {
    pub(crate) fn content_blocks(&self) -> Vec<ContentBlock> {
        self.content
            .iter()
            .filter_map(|part| match part {
                AssistantPart::Content(block) => Some(block.clone()),
                AssistantPart::Semantic(_) => None,
            })
            .collect()
    }

    pub(crate) fn tool_calls(&self) -> Vec<ToolCall> {
        tool_calls_from_parts(&self.content)
    }

    pub(crate) fn replace_content(&mut self, replacement: Vec<ContentBlock>) {
        let insertion_index = self
            .content
            .iter()
            .take_while(|part| !matches!(part, AssistantPart::Content(_)))
            .filter(|part| matches!(part, AssistantPart::Semantic(_)))
            .count();
        self.content
            .retain(|part| !matches!(part, AssistantPart::Content(_)));
        self.content.splice(
            insertion_index..insertion_index,
            replacement.into_iter().map(AssistantPart::Content),
        );
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ToolOutcome {
    Success,
    Failure,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "role", rename_all = "snake_case")]
pub(crate) enum Message {
    System {
        content: Vec<ContentBlock>,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    User {
        content: Vec<ContentBlock>,
        /// Model-only context that the Runtime gave with a Turn start or a
        /// steer, not the user's own words. A completion adapter may present it
        /// apart from the user's text.
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        context: bool,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    Assistant {
        content: Vec<AssistantPart>,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    Tool {
        tool_call_id: String,
        name: String,
        outcome: ToolOutcome,
        content: Vec<ContentBlock>,
        #[serde(default, rename = "_meta", skip_serializing_if = "Option::is_none")]
        meta: Option<serde_json::Map<String, Value>>,
        #[serde(skip)]
        unknown: UnknownFields,
    },
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum StoredMessageSource {
    GeneratedSystem,
    History,
    Injection,
}

/// Fields a saved record held that this build does not know. A save writes them back as they
/// were, so a newer build's fields survive a restore (ADR 0044).
pub(crate) type UnknownFields = std::collections::BTreeMap<String, Value>;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct StoredMessage {
    pub message: Message,
    pub source: StoredMessageSource,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub turn_index: Option<u64>,
    /// The ID of the Turn whose group holds the message. Every message of a group carries the
    /// same label, or none: context waiting for the next Turn stays unlabelled until a Turn
    /// adopts its group, and a compaction labels the whole rebuilt group with the Turn running
    /// or last ended when it ran.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub turn_id: Option<String>,
    /// Set on the note Core appends when instructions are set or removed.
    /// Compaction keeps only the newest note of each live key.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub instructions: Option<InstructionsNote>,
    /// The fields a saved message held beyond this build's. Never part of the wire form: the
    /// checkpoint writes them back with the message they came with.
    #[serde(skip)]
    pub unknown: UnknownFields,
}

/// What an injected instructions note does to the instructions held for its
/// key.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum InstructionsNote {
    /// The note carries the live text for `key`, which held none.
    Upsert {
        key: String,
        /// The fields a saved note held beyond this build's. Never part of the wire form.
        #[serde(skip)]
        unknown: UnknownFields,
    },
    /// The note carries the live text for `key` and says it replaces the text
    /// the key held. `carried` is the text of the plain note for the same
    /// content: compaction carries it in place of this note, since the
    /// replaced text is gone from the rebuilt history.
    Overwrite {
        key: String,
        carried: String,
        /// The fields a saved note held beyond this build's. Never part of the wire form.
        #[serde(skip)]
        unknown: UnknownFields,
    },
    /// The note says the instructions for `key` no longer apply.
    Delete {
        key: String,
        /// The fields a saved note held beyond this build's. Never part of the wire form.
        #[serde(skip)]
        unknown: UnknownFields,
    },
}

impl InstructionsNote {
    pub(crate) fn key(&self) -> &str {
        match self {
            Self::Upsert { key, .. } | Self::Overwrite { key, .. } | Self::Delete { key, .. } => {
                key
            }
        }
    }

    /// Whether the note sets text, so its key is live while it is the newest.
    pub(crate) fn sets_text(&self) -> bool {
        match self {
            Self::Upsert { .. } | Self::Overwrite { .. } => true,
            Self::Delete { .. } => false,
        }
    }
}

/// Instructions keys under these prefixes, in any letter case, hold Core's
/// catalogs. A Runtime cannot set or remove them, so no Runtime key reads like
/// one of Core's to the model. The instructions bound leaves them out, since
/// the size checks already count the catalogs in the system prompt.
const CORE_KEY_PREFIXES: [&str; 2] = ["core.", "core:"];

/// The longest instructions key, in characters.
pub(crate) const MAX_INSTRUCTIONS_KEY_CHARS: usize = 128;

/// Keys use letters, digits, `.`, `_`, `:` and `-`, so a note can show one in a
/// tag attribute without escaping.
pub(crate) fn validate_instructions_key(key: &str) -> Result<(), String> {
    if key.is_empty() {
        return Err("instructions key must not be empty".to_string());
    }
    if key.chars().count() > MAX_INSTRUCTIONS_KEY_CHARS {
        return Err(format!(
            "instructions key must be at most {MAX_INSTRUCTIONS_KEY_CHARS} characters"
        ));
    }
    if !key
        .chars()
        .all(|character| character.is_ascii_alphanumeric() || "._:-".contains(character))
    {
        return Err(
            "instructions key may contain only ASCII letters, digits, '.', '_', ':' and '-'"
                .to_string(),
        );
    }
    Ok(())
}

pub(crate) fn is_core_key(key: &str) -> bool {
    CORE_KEY_PREFIXES.iter().any(|prefix| {
        key.get(..prefix.len())
            .is_some_and(|start| start.eq_ignore_ascii_case(prefix))
    })
}

/// Checks a key a Runtime names: its shape, and that it is not a core key.
/// Checkpoint restore checks only the shape, since it restores Core's own
/// notes.
pub(crate) fn validate_runtime_instructions_key(key: &str) -> Result<(), String> {
    validate_instructions_key(key)?;
    reject_core_key(key)
}

fn reject_core_key(key: &str) -> Result<(), String> {
    if is_core_key(key) {
        return Err(
            "instructions keys starting with 'core.' or 'core:', in any letter case, \
             are reserved for the harness"
                .to_string(),
        );
    }
    Ok(())
}

impl Message {
    pub(crate) fn system_text(content: impl Into<String>) -> Self {
        Self::System {
            unknown: Default::default(),
            content: vec![ContentBlock::text(content)],
        }
    }

    pub(crate) fn user(content: Vec<ContentBlock>) -> Self {
        Self::User {
            unknown: Default::default(),
            content,
            context: false,
        }
    }

    pub(crate) fn context(content: Vec<ContentBlock>) -> Self {
        Self::User {
            unknown: Default::default(),
            content,
            context: true,
        }
    }

    pub(crate) fn user_text(content: impl Into<String>) -> Self {
        Self::user(text_content(content))
    }

    pub(crate) fn assistant(content: Vec<AssistantPart>) -> Self {
        Self::Assistant {
            unknown: Default::default(),
            content,
        }
    }

    pub(crate) fn tool(
        call_id: String,
        name: String,
        outcome: ToolOutcome,
        content: Vec<ContentBlock>,
        meta: Option<serde_json::Map<String, Value>>,
    ) -> Self {
        Self::Tool {
            unknown: Default::default(),
            tool_call_id: call_id,
            name,
            outcome,
            content,
            meta,
        }
    }

    #[cfg(test)]
    pub(crate) fn tool_success(call_id: String, name: String, content: Vec<ContentBlock>) -> Self {
        Self::tool(call_id, name, ToolOutcome::Success, content, None)
    }

    pub(crate) fn tool_failure(call_id: String, name: String, content: Vec<ContentBlock>) -> Self {
        Self::tool(call_id, name, ToolOutcome::Failure, content, None)
    }

    #[cfg(test)]
    pub(crate) fn tool_success_text(
        call_id: String,
        name: String,
        content: impl Into<String>,
    ) -> Self {
        Self::tool_success(call_id, name, text_content(content))
    }

    #[cfg(test)]
    pub(crate) fn tool_failure_text(
        call_id: String,
        name: String,
        content: impl Into<String>,
    ) -> Self {
        Self::tool_failure(call_id, name, text_content(content))
    }

    #[cfg(test)]
    pub(crate) fn tool_calls(&self) -> Vec<ToolCall> {
        let Self::Assistant { content, .. } = self else {
            return Vec::new();
        };
        tool_calls_from_parts(content)
    }

    pub(crate) fn validate(&self) -> Result<(), CoreError> {
        match self {
            Self::System { content, .. } => {
                validate_non_empty_content(content, "system message content")?;
                if content
                    .iter()
                    .any(|block| !matches!(block.block(), rmcp::model::ContentBlock::Text(_)))
                {
                    return Err(CoreError::invalid_command(
                        "system messages may contain only text blocks",
                    ));
                }
            }
            Self::User { content, .. } => {
                validate_non_empty_content(content, "user message content")?;
                validate_image_sources(content)?;
            }
            Self::Assistant { content, .. } => validate_assistant_parts(content)?,
            Self::Tool { content, .. } => validate_image_sources(content)?,
        }
        Ok(())
    }
}

/// Refuses assistant parts no assistant message may hold: none at all, a
/// reasoning part without items, or a source image. Only a Runtime gives Core a
/// source image, for bytes it holds; a model, or a Hook or an import speaking
/// for one, cannot.
pub(crate) fn validate_assistant_parts(parts: &[AssistantPart]) -> Result<(), CoreError> {
    if parts.is_empty() {
        return Err(CoreError::invalid_command(
            "assistant message must contain at least one assistant part",
        ));
    }
    for part in parts {
        match part {
            AssistantPart::Content(block) => validate_assistant_content([block])?,
            AssistantPart::Semantic(AssistantSemanticPart::Reasoning { content, .. })
                if content.is_empty() =>
            {
                return Err(CoreError::invalid_command(
                    "reasoning part must contain at least one reasoning item",
                ));
            }
            _ => {}
        }
    }
    Ok(())
}

/// Refuses a source image in assistant content, well-formed or not; see
/// `validate_assistant_parts`.
pub(crate) fn validate_assistant_content<'a>(
    content: impl IntoIterator<Item = &'a ContentBlock>,
) -> Result<(), CoreError> {
    if content.into_iter().any(is_source_image) {
        return Err(CoreError::invalid_command(
            "assistant content cannot hold a source image",
        ));
    }
    Ok(())
}

pub(crate) fn tool_calls_from_parts(parts: &[AssistantPart]) -> Vec<ToolCall> {
    parts
        .iter()
        .filter_map(|part| match part {
            AssistantPart::Semantic(AssistantSemanticPart::ToolCall {
                id,
                name,
                arguments,
                ..
            }) => Some(match arguments {
                ToolArguments::Json { value, .. } => ToolCall {
                    id: id.clone(),
                    name: name.clone(),
                    arguments: value.clone(),
                    argument_error: None,
                },
                ToolArguments::InvalidJson { error, .. } => ToolCall {
                    id: id.clone(),
                    name: name.clone(),
                    arguments: json!({}),
                    argument_error: Some(error.clone()),
                },
            }),
            AssistantPart::Content(_)
            | AssistantPart::Semantic(AssistantSemanticPart::Reasoning { .. }) => None,
        })
        .collect()
}

impl StoredMessage {
    /// Whether the message is a note under one of Core's keys.
    pub(crate) fn is_core_instructions(&self) -> bool {
        self.instructions
            .as_ref()
            .is_some_and(|note| is_core_key(note.key()))
    }

    pub(crate) fn visible(message: Message) -> Self {
        Self {
            message,
            source: StoredMessageSource::History,
            turn_index: None,
            turn_id: None,
            instructions: None,
            unknown: Default::default(),
        }
    }

    pub(crate) fn injected(message: Message) -> Self {
        Self {
            message,
            source: StoredMessageSource::Injection,
            turn_index: None,
            turn_id: None,
            instructions: None,
            unknown: Default::default(),
        }
    }

    /// An injected context message that notes a change to the instructions
    /// held for a key.
    pub(crate) fn instructions(note: InstructionsNote, text: String) -> Self {
        Self {
            instructions: Some(note),
            ..Self::injected(Message::context(vec![ContentBlock::text(text)]))
        }
    }

    pub(crate) fn generated_system(message: Message) -> Self {
        Self {
            message,
            source: StoredMessageSource::GeneratedSystem,
            turn_index: None,
            turn_id: None,
            instructions: None,
            unknown: Default::default(),
        }
    }

    pub(crate) fn is_injected(&self) -> bool {
        self.source == StoredMessageSource::Injection
    }

    pub(crate) fn is_generated_system(&self) -> bool {
        self.source == StoredMessageSource::GeneratedSystem
    }

    /// A user message a person or a caller sent, not one Core or a Runtime injected, such
    /// as a context message, a note or an agent's message. The carry, the cut of a new
    /// message and the search for a carried Turn input all count these, so they agree.
    pub(crate) fn is_sent_user_message(&self) -> bool {
        self.source == StoredMessageSource::History && matches!(self.message, Message::User { .. })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::testing::*;
    use crate::core::wire::content::{
        Annotations, AudioContent, EmbeddedResource, Icon, IconTheme, ImageContent, MetaObject,
        Resource, ResourceContents, Role as ContentRole, TextContent,
    };

    #[test]
    fn message_content_round_trips_all_block_variants() {
        assert!(
            serde_json::from_value::<Message>(json!({
                "role": "user",
                "content": "legacy text"
            }))
            .is_err()
        );

        let content = vec![
            rmcp::model::ContentBlock::Text(
                TextContent::new("text")
                    .with_annotations(
                        serde_json::from_value::<Annotations>(json!({
                            "audience": [ContentRole::Assistant],
                            "priority": 0.9,
                            "lastModified": "2026-07-27T12:00:00Z"
                        }))
                        .expect("annotation fixture is valid MCP"),
                    )
                    .with_meta(MetaObject(serde_json::Map::from_iter([(
                        "block".to_string(),
                        json!(true),
                    )]))),
            ),
            rmcp::model::ContentBlock::Image(ImageContent::new("aW1hZ2U=", "image/png")),
            rmcp::model::ContentBlock::Audio(AudioContent::new("YXVkaW8=", "audio/wav")),
            rmcp::model::ContentBlock::resource_link(
                Resource::new("https://example.com/reference.pdf", "reference.pdf")
                    .with_mime_type("application/pdf")
                    .with_size(42)
                    .with_icons(vec![
                        Icon::new("https://example.com/icon.png")
                            .with_mime_type("image/png")
                            .with_sizes(vec!["48x48".to_string()])
                            .with_theme(IconTheme::Dark),
                    ]),
            ),
            rmcp::model::ContentBlock::Resource(EmbeddedResource::new(
                ResourceContents::TextResourceContents {
                    uri: "file:///workspace/notes.txt".to_string(),
                    mime_type: Some("text/plain".to_string()),
                    text: "resource text".to_string(),
                    meta: None,
                },
            )),
            rmcp::model::ContentBlock::Resource(EmbeddedResource::new(
                ResourceContents::BlobResourceContents {
                    uri: "file:///workspace/archive.bin".to_string(),
                    mime_type: Some("application/octet-stream".to_string()),
                    blob: "YmxvYg==".to_string(),
                    meta: None,
                },
            )),
        ];
        let content: Vec<ContentBlock> = content.into_iter().map(ContentBlock::from).collect();
        let message =
            Message::tool_success("tool-1".to_string(), "inspect".to_string(), content.clone());

        let restored: Message =
            serde_json::from_value(serde_json::to_value(message).unwrap()).unwrap();

        assert_eq!(message_content(&restored), content);
    }
}
