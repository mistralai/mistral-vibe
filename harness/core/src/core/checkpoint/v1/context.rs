use serde::{Deserialize, Serialize};

use crate::core::config::HarnessConfig;
use crate::core::model_context::ModelContext;
use crate::core::prompt::generated_system_prompt;
use crate::core::wire::message::{
    InstructionsNote, Message, StoredMessage, StoredMessageSource, UnknownFields,
    validate_instructions_key,
};

use super::schema::CheckpointMessage;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(super) struct CheckpointContext {
    messages: Vec<CheckpointStoredMessage>,
    /// The index, counting the generated system prompt, of the running Turn's input message;
    /// `null` when it has none. Written only when the Turn's `delivered_steering` does not
    /// find it, as for a context input, so a checkpoint of a user's Turn reads as it did
    /// before this field existed.
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        with = "recorded_turn_input"
    )]
    turn_input: Option<Option<usize>>,
    /// Count of trailing messages waiting for the next Turn, written only when a restore would
    /// infer a different count from the messages and Turn state.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    waiting_context: Option<usize>,
    /// Fields a newer build wrote on the context object, written back as they were (ADR 0044).
    #[serde(flatten)]
    unknown: UnknownFields,
}

/// `turn_input` as written: absent (`None`), `null` (`Some(None)`) or an index.
mod recorded_turn_input {
    use serde::{Deserialize, Deserializer, Serialize, Serializer};

    pub(super) fn serialize<S: Serializer>(
        value: &Option<Option<usize>>,
        serializer: S,
    ) -> Result<S::Ok, S::Error> {
        value.flatten().serialize(serializer)
    }

    pub(super) fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<Option<usize>>, D::Error> {
        Option::<usize>::deserialize(deserializer).map(Some)
    }
}

pub(super) struct RestoredContext {
    pub(super) context: ModelContext,
    pub(super) turn_input: Option<Option<usize>>,
    pub(super) waiting_context: Option<usize>,
}

impl CheckpointContext {
    /// `turn_input`: the running Turn's input to record, when a restore would not find it.
    /// `waiting_context`: the waiting context count to record, when a restore would infer another.
    pub(super) fn capture(
        context: &ModelContext,
        turn_input: Option<Option<usize>>,
        waiting_context: Option<usize>,
    ) -> Result<Self, String> {
        let mut generated_system_count = 0;
        let mut messages = Vec::with_capacity(context.message_count());
        for (index, message) in context.messages().iter().enumerate() {
            if message.is_generated_system() {
                message
                    .message
                    .validate()
                    .map_err(|error| error.detail().to_string())?;
                generated_system_count += 1;
                if index != 0 || !matches!(message.message, Message::System { .. }) {
                    return Err(
                        "generated system prompt must be the first system message".to_string()
                    );
                }
                continue;
            }
            messages.push(CheckpointStoredMessage::capture(message)?);
        }
        if !context.is_empty() && generated_system_count != 1 {
            return Err(
                "non-empty model context must contain one generated system prompt".to_string(),
            );
        }
        if !context.is_empty() && messages.is_empty() {
            return Err(
                "non-empty model context cannot contain only the generated prompt".to_string(),
            );
        }
        Ok(Self {
            messages,
            turn_input,
            waiting_context,
            unknown: context.unknown_fields().clone(),
        })
    }

    /// The model context, plus the running Turn's input and waiting context count when recorded.
    pub(super) fn restore(
        self,
        config: &HarnessConfig,
        tool_group_inventory_prompt_section: &str,
    ) -> Result<RestoredContext, String> {
        let mut messages = self
            .messages
            .into_iter()
            .map(CheckpointStoredMessage::restore)
            .collect::<Result<Vec<_>, _>>()?;
        if !messages.is_empty() {
            messages.insert(
                0,
                StoredMessage::generated_system(Message::system_text(generated_system_prompt(
                    config,
                    tool_group_inventory_prompt_section,
                ))),
            );
        }
        Ok(RestoredContext {
            context: ModelContext::restored(messages).with_unknown_fields(self.unknown),
            turn_input: self.turn_input,
            waiting_context: self.waiting_context,
        })
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum CheckpointMessageSource {
    History,
    Injection,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(super) struct CheckpointStoredMessage {
    message: CheckpointMessage,
    source: CheckpointMessageSource,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    turn_index: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    turn_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    instructions: Option<CheckpointInstructionsNote>,
    /// Fields this build does not know, written back as they were (ADR 0044).
    #[serde(flatten)]
    unknown: UnknownFields,
}

/// An instructions note as saved. Each variant keeps the keys this build does not know on the
/// note object itself (ADR 0044).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(super) enum CheckpointInstructionsNote {
    Upsert {
        key: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Overwrite {
        key: String,
        carried: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Delete {
        key: String,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointInstructionsNote {
    fn capture(note: &InstructionsNote) -> Self {
        match note {
            InstructionsNote::Upsert { key, unknown } => Self::Upsert {
                key: key.clone(),
                unknown: unknown.clone(),
            },
            InstructionsNote::Overwrite {
                key,
                carried,
                unknown,
            } => Self::Overwrite {
                key: key.clone(),
                carried: carried.clone(),
                unknown: unknown.clone(),
            },
            InstructionsNote::Delete { key, unknown } => Self::Delete {
                key: key.clone(),
                unknown: unknown.clone(),
            },
        }
    }

    fn restore(self) -> InstructionsNote {
        match self {
            Self::Upsert { key, unknown } => InstructionsNote::Upsert { key, unknown },
            Self::Overwrite {
                key,
                carried,
                unknown,
            } => InstructionsNote::Overwrite {
                key,
                carried,
                unknown,
            },
            Self::Delete { key, unknown } => InstructionsNote::Delete { key, unknown },
        }
    }
}

impl CheckpointStoredMessage {
    pub(super) fn capture(message: &StoredMessage) -> Result<Self, String> {
        message
            .message
            .validate()
            .map_err(|error| error.detail().to_string())?;
        let source = match message.source {
            StoredMessageSource::GeneratedSystem => {
                return Err("generated system prompt cannot be checkpointed as history".to_string());
            }
            StoredMessageSource::History => CheckpointMessageSource::History,
            StoredMessageSource::Injection => CheckpointMessageSource::Injection,
        };
        Ok(Self {
            message: CheckpointMessage::capture(&message.message),
            source,
            turn_index: message.turn_index,
            turn_id: message.turn_id.clone(),
            instructions: message
                .instructions
                .as_ref()
                .map(CheckpointInstructionsNote::capture),
            unknown: message.unknown.clone(),
        })
    }

    pub(super) fn restore(self) -> Result<StoredMessage, String> {
        let message = self.message.restore();
        message
            .validate()
            .map_err(|error| error.detail().to_string())?;
        if self
            .turn_id
            .as_deref()
            .is_some_and(|id| id.trim().is_empty())
        {
            return Err("a message's Turn ID must not be empty".to_string());
        }
        let instructions = self.instructions.map(CheckpointInstructionsNote::restore);
        if let Some(note) = &instructions {
            validate_instructions_key(note.key())?;
            if let InstructionsNote::Overwrite { carried, .. } = note
                && carried.trim().is_empty()
            {
                return Err("an instructions overwrite note must carry text".to_string());
            }
            if self.source != CheckpointMessageSource::Injection
                || !matches!(message, Message::User { context: true, .. })
            {
                return Err("only injected context messages can be instructions notes".to_string());
            }
        }
        Ok(StoredMessage {
            message,
            turn_index: self.turn_index,
            turn_id: self.turn_id,
            instructions,
            unknown: self.unknown,
            source: match self.source {
                CheckpointMessageSource::History => StoredMessageSource::History,
                CheckpointMessageSource::Injection => StoredMessageSource::Injection,
            },
        })
    }

    pub(super) fn capture_steering(message: &StoredMessage, label: &str) -> Result<Self, String> {
        validate_steering(message, label)?;
        Self::capture(message)
    }

    pub(super) fn restore_steering(self, label: &str) -> Result<StoredMessage, String> {
        let message = self.restore()?;
        validate_steering(&message, label)?;
        Ok(message)
    }

    pub(super) fn capture_injected_context(
        message: &StoredMessage,
        label: &str,
    ) -> Result<Self, String> {
        validate_injected_context(message, label)?;
        Self::capture(message)
    }

    pub(super) fn restore_injected_context(self, label: &str) -> Result<StoredMessage, String> {
        let message = self.restore()?;
        validate_injected_context(&message, label)?;
        Ok(message)
    }
}

/// Steering is a visible user message, or an injected context message.
fn validate_steering(message: &StoredMessage, label: &str) -> Result<(), String> {
    let valid = match (&message.source, &message.message) {
        (StoredMessageSource::History, Message::User { context, .. }) => !context,
        (StoredMessageSource::Injection, Message::User { context, .. }) => *context,
        _ => false,
    };
    if !valid {
        return Err(format!(
            "{label} must contain visible user messages or injected context messages"
        ));
    }
    Ok(())
}

fn validate_injected_context(message: &StoredMessage, label: &str) -> Result<(), String> {
    if message.source != StoredMessageSource::Injection
        || !matches!(message.message, Message::User { context: true, .. })
    {
        return Err(format!("{label} must contain injected context messages"));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::wire::content::text_content;

    #[test]
    fn pending_context_restores_only_injected_context_messages() {
        let context = StoredMessage::injected(Message::context(text_content("frozen")));
        let checkpoint =
            CheckpointStoredMessage::capture_injected_context(&context, "pending context").unwrap();
        assert_eq!(
            checkpoint.restore_injected_context("pending context"),
            Ok(context)
        );

        for message in [
            StoredMessage::injected(Message::user(text_content("deploy"))),
            StoredMessage::visible(Message::context(text_content("frozen"))),
        ] {
            let checkpoint = CheckpointStoredMessage::capture(&message).unwrap();
            assert_eq!(
                checkpoint.restore_injected_context("pending context"),
                Err("pending context must contain injected context messages".to_string())
            );
            assert!(
                CheckpointStoredMessage::capture_injected_context(&message, "pending context")
                    .is_err()
            );
        }
    }

    #[test]
    fn instructions_note_keeps_unknown_fields_and_writes_them_back() {
        let saved = serde_json::json!({
            "message": {"role": "user", "content": [{"type": "text", "text": "text"}], "context": true},
            "source": "injection",
            "instructions": {"kind": "overwrite", "key": "model", "carried": "plain", "newer": 3},
        });
        let loaded: CheckpointStoredMessage = serde_json::from_value(saved).unwrap();
        let restored = loaded.restore().unwrap();
        assert_eq!(
            restored.instructions,
            Some(InstructionsNote::Overwrite {
                key: "model".to_string(),
                carried: "plain".to_string(),
                unknown: UnknownFields::from([("newer".to_string(), serde_json::json!(3))]),
            })
        );
        let written =
            serde_json::to_value(CheckpointStoredMessage::capture(&restored).unwrap()).unwrap();
        assert_eq!(
            written["instructions"],
            serde_json::json!({"kind": "overwrite", "key": "model", "carried": "plain", "newer": 3})
        );
    }

    #[test]
    fn instructions_notes_round_trip_beside_unmarked_context() {
        let previous: CheckpointStoredMessage = serde_json::from_value(serde_json::json!({
            "message": {"role": "user", "content": [{"type": "text", "text": "frozen"}], "context": true},
            "source": "injection",
        }))
        .unwrap();
        assert_eq!(
            previous.restore(),
            Ok(StoredMessage::injected(Message::context(text_content(
                "frozen"
            ))))
        );

        for (note, expected) in [
            (
                InstructionsNote::Upsert {
                    key: "model".to_string(),
                    unknown: Default::default(),
                },
                serde_json::json!({"kind": "upsert", "key": "model"}),
            ),
            (
                InstructionsNote::Overwrite {
                    key: "model".to_string(),
                    carried: "plain".to_string(),
                    unknown: Default::default(),
                },
                serde_json::json!({"kind": "overwrite", "key": "model", "carried": "plain"}),
            ),
            (
                InstructionsNote::Delete {
                    key: "model".to_string(),
                    unknown: Default::default(),
                },
                serde_json::json!({"kind": "delete", "key": "model"}),
            ),
        ] {
            let stored = StoredMessage::instructions(note, "text".to_string());
            let value =
                serde_json::to_value(CheckpointStoredMessage::capture(&stored).unwrap()).unwrap();
            assert_eq!(value["instructions"], expected);
            let restored: CheckpointStoredMessage = serde_json::from_value(value).unwrap();
            assert_eq!(restored.restore(), Ok(stored));
        }
    }

    #[test]
    fn an_overwrite_note_without_carried_text_does_not_restore() {
        let checkpoint: CheckpointStoredMessage = serde_json::from_value(serde_json::json!({
            "message": {"role": "user", "content": [{"type": "text", "text": "deploy"}], "context": true},
            "source": "injection",
            "instructions": {"kind": "overwrite", "key": "deploys", "carried": " "},
        }))
        .unwrap();
        assert_eq!(
            checkpoint.restore(),
            Err("an instructions overwrite note must carry text".to_string())
        );
    }

    #[test]
    fn a_message_keeps_the_fields_a_newer_build_wrote_on_it() {
        let saved = serde_json::json!({
            "message": {"role": "user", "content": [{"type": "text", "text": "deploy"}]},
            "source": "history",
            "turn_index": 3,
            "saved_by_newer_build": {"priority": 2},
        });
        let checkpoint: CheckpointStoredMessage =
            serde_json::from_value(saved.clone()).expect("a newer field on a message loads");
        let restored = checkpoint.restore().expect("the message restores");
        let recaptured = CheckpointStoredMessage::capture(&restored).unwrap();
        assert_eq!(serde_json::to_value(recaptured).unwrap(), saved);
    }

    #[test]
    fn a_message_built_in_this_build_has_no_fields_to_keep() {
        let message = StoredMessage::visible(Message::user(text_content("deploy")));
        let value =
            serde_json::to_value(CheckpointStoredMessage::capture(&message).unwrap()).unwrap();
        assert!(value.get("saved_by_newer_build").is_none());
        assert_eq!(
            value.as_object().unwrap().keys().collect::<Vec<_>>(),
            ["message", "source"]
        );
    }

    #[test]
    fn only_injected_context_messages_restore_as_instructions_notes() {
        let checkpoint: CheckpointStoredMessage = serde_json::from_value(serde_json::json!({
            "message": {"role": "user", "content": [{"type": "text", "text": "deploy"}]},
            "source": "history",
            "instructions": {"kind": "upsert", "key": "deploys"},
        }))
        .unwrap();
        assert_eq!(
            checkpoint.restore(),
            Err("only injected context messages can be instructions notes".to_string())
        );
    }
}
