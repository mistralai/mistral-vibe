//! Attributed agent input shared by command and notification handling.

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::{render_template, validate_template};
use crate::core::error::CoreError;
use crate::core::step_protocol::TurnStopReason;
use crate::core::wire::content::{ContentBlock, validate_non_empty_content};
use crate::core::wire::message::UnknownFields;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct AgentMessageSettings {
    pub header: String,
    pub current_task: String,
    pub inherited_task: String,
    /// Result text for each tool call still running when a conversation is copied to a new agent.
    pub inherited_pending_call: String,
}

impl AgentMessageSettings {
    pub(crate) fn validate(&self) -> Result<(), CoreError> {
        for (template, tokens, name) in [
            (
                &self.header,
                &["kind", "sender_agent_path"][..],
                "settings.prompts.agent_messages.header",
            ),
            (
                &self.current_task,
                &["recipient_agent_path", "sender_agent_path"][..],
                "settings.prompts.agent_messages.current_task",
            ),
            (
                &self.inherited_task,
                &[
                    "source_agent_path",
                    "recipient_agent_path",
                    "sender_agent_path",
                ][..],
                "settings.prompts.agent_messages.inherited_task",
            ),
            (
                &self.inherited_pending_call,
                &[][..],
                "settings.prompts.agent_messages.inherited_pending_call",
            ),
        ] {
            validate_template(template, tokens, name)?;
        }
        Ok(())
    }
}

/// Every task names its recipient, so the recipient knows which agent it is.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum AgentTaskContext {
    Current {
        recipient_agent_path: String,
    },
    Inherited {
        recipient_agent_path: String,
        source_agent_path: String,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum AgentMessageContext {
    Task {
        sender_agent_path: String,
        context: AgentTaskContext,
        content: Vec<ContentBlock>,
    },
    Message {
        sender_agent_path: String,
        content: Vec<ContentBlock>,
    },
    Result {
        sender_agent_path: String,
        termination: AgentResultTermination,
    },
}

/// A stop reason as the child agent reported it. A reason this build does not know is kept raw,
/// so a newer build's reason survives a checkpoint unchanged.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(untagged)]
pub(crate) enum AgentStopReason {
    Known(TurnStopReason),
    Raw(String),
}

impl AgentStopReason {
    /// The wire form carries only the reasons this build's Runtime reads: a raw one stays in the
    /// checkpoint and is left out of the protocol (ADR 0044).
    fn not_on_the_wire(stop_reason: &Option<Self>) -> bool {
        !matches!(stop_reason, Some(Self::Known(_)))
    }
}

/// Each variant keeps the fields a newer build wrote on its outcome object (`unknown`);
/// `Failed` also keeps those on its error object (`error_unknown`). The wire form never carries them.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "outcome", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum AgentResultTermination {
    Completed {
        #[serde(default)]
        output: Value,
        #[serde(default, skip_serializing_if = "AgentStopReason::not_on_the_wire")]
        stop_reason: Option<AgentStopReason>,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    Failed {
        error: AgentResultError,
        #[serde(skip)]
        unknown: UnknownFields,
        #[serde(skip)]
        error_unknown: UnknownFields,
    },
    Cancelled {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        reason: Option<String>,
        #[serde(default, skip_serializing_if = "Value::is_null")]
        output: Value,
        #[serde(skip)]
        unknown: UnknownFields,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct AgentResultError {
    pub message: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub code: Option<String>,
    #[serde(default)]
    pub details: Value,
}

/// `continue_hint` says whether a message from this agent resumes an idle child; a result that
/// did not finish then tells the model so.
pub(crate) fn render_agent_message(
    message: AgentMessageContext,
    settings: &AgentMessageSettings,
    continue_hint: bool,
) -> Result<Vec<ContentBlock>, CoreError> {
    let task_context = match &message {
        AgentMessageContext::Task { context, .. } => Some(context.clone()),
        _ => None,
    };
    let (sender_agent_path, kind, body) = match message {
        AgentMessageContext::Task {
            sender_agent_path,
            content,
            ..
        } => (sender_agent_path, "task", content),
        AgentMessageContext::Message {
            sender_agent_path,
            content,
        } => (sender_agent_path, "message", content),
        AgentMessageContext::Result {
            sender_agent_path,
            termination,
        } => {
            let text = match termination {
                AgentResultTermination::Completed {
                    output,
                    stop_reason: Some(AgentStopReason::Known(TurnStopReason::IterationLimit)),
                    ..
                } => render_stopped_result(
                    "iteration limit reached before the agent finished",
                    &sender_agent_path,
                    &output,
                    continue_hint,
                ),
                AgentResultTermination::Completed {
                    output,
                    stop_reason: Some(AgentStopReason::Known(TurnStopReason::OutputLimit)),
                    ..
                } => render_stopped_result(
                    "output limit reached before the agent finished its reply",
                    &sender_agent_path,
                    &output,
                    continue_hint,
                ),
                AgentResultTermination::Completed {
                    output,
                    stop_reason: Some(AgentStopReason::Known(TurnStopReason::RepeatedToolFailure)),
                    ..
                } => render_stopped_result(
                    "the same tool call failed repeatedly before the agent finished",
                    &sender_agent_path,
                    &output,
                    continue_hint,
                ),
                AgentResultTermination::Completed { output, .. } => {
                    format!("Status: completed\nOutput: {}", render_output(&output))
                }
                AgentResultTermination::Failed { error, .. } => render_failed_result(&error),
                AgentResultTermination::Cancelled { reason, output, .. } => {
                    render_cancelled_result(
                        &sender_agent_path,
                        reason.as_deref(),
                        &output,
                        continue_hint,
                    )
                }
            };
            (sender_agent_path, "result", vec![ContentBlock::text(text)])
        }
    };
    if sender_agent_path.trim().is_empty() {
        return Err(CoreError::invalid_command(
            "agent message sender path must not be empty",
        ));
    }
    validate_non_empty_content(&body, "agent message content")?;
    let mut content = vec![ContentBlock::text(
        render_template(
            &settings.header,
            &[("kind", kind), ("sender_agent_path", &sender_agent_path)],
        )
        .map_err(CoreError::invariant)?,
    )];
    if let Some(context) = task_context {
        let text = match context {
            AgentTaskContext::Current {
                recipient_agent_path,
            } => {
                validate_path(&recipient_agent_path)?;
                render_template(
                    &settings.current_task,
                    &[
                        ("recipient_agent_path", &recipient_agent_path),
                        ("sender_agent_path", &sender_agent_path),
                    ],
                )
                .map_err(CoreError::invariant)?
            }
            AgentTaskContext::Inherited {
                recipient_agent_path,
                source_agent_path,
            } => {
                validate_path(&recipient_agent_path)?;
                validate_path(&source_agent_path)?;
                render_template(
                    &settings.inherited_task,
                    &[
                        ("recipient_agent_path", &recipient_agent_path),
                        ("source_agent_path", &source_agent_path),
                        ("sender_agent_path", &sender_agent_path),
                    ],
                )
                .map_err(CoreError::invariant)?
            }
        };
        content.push(ContentBlock::text(text));
    }
    content.extend(body);
    Ok(content)
}

/// Output is the agent's last message as Session content blocks. A text block reads as its text, so
/// the model does not quote JSON back to the user. Any other block, and output that is not a list
/// of blocks, stays JSON, so nothing is dropped.
/// shortcut: a non-text block reaches the model as JSON text, not as a content block; pass it as
/// a block once Core turns Session content into model content.
fn render_output(output: &Value) -> String {
    match output {
        Value::Array(blocks) if !blocks.is_empty() => blocks
            .iter()
            .map(render_output_block)
            .collect::<Vec<_>>()
            .join("\n"),
        _ => output.to_string(),
    }
}

fn render_output_block(block: &Value) -> String {
    match (
        block.get("type").and_then(Value::as_str),
        block.get("text").and_then(Value::as_str),
    ) {
        (Some("text"), Some(text)) => text.to_owned(),
        _ => block.to_string(),
    }
}

/// The error's message reads as written; its code and details follow when set.
fn render_failed_result(error: &AgentResultError) -> String {
    let mut text = format!("Status: failed\nError: {}", error.message);
    if let Some(code) = &error.code {
        text.push_str(&format!("\nCode: {code}"));
    }
    if !error.details.is_null() {
        text.push_str(&format!("\nDetails: {}", error.details));
    }
    text
}

/// A Turn stopped by its iteration or output limit did not finish; its output is the agent's last
/// message, if it had text.
fn render_stopped_result(
    reason: &str,
    sender_agent_path: &str,
    output: &Value,
    continue_hint: bool,
) -> String {
    let mut text = format!("Status: stopped, {reason}");
    push_partial_output_and_continue_hint(&mut text, sender_agent_path, output, continue_hint);
    text
}

/// A cancelled agent did not finish; it keeps its history and can continue.
fn render_cancelled_result(
    sender_agent_path: &str,
    reason: Option<&str>,
    output: &Value,
    continue_hint: bool,
) -> String {
    let mut text = "Status: cancelled".to_owned();
    if let Some(reason) = reason {
        text.push_str(&format!("\nReason: {reason}"));
    }
    push_partial_output_and_continue_hint(&mut text, sender_agent_path, output, continue_hint);
    text
}

/// Partial output is only the content of the agent's last assistant message. The hint is left out
/// when a message would not start a turn for the idle agent.
fn push_partial_output_and_continue_hint(
    text: &mut String,
    sender_agent_path: &str,
    output: &Value,
    continue_hint: bool,
) {
    let has_output = match output {
        Value::Null => false,
        Value::Array(blocks) => !blocks.is_empty(),
        _ => true,
    };
    if has_output {
        text.push_str(&format!("\nPartial output: {}", render_output(output)));
    }
    if !continue_hint {
        return;
    }
    text.push_str(&format!(
        "\nTo let it continue with its history, send a message to {sender_agent_path}."
    ));
}

fn validate_path(path: &str) -> Result<(), CoreError> {
    if path.trim().is_empty() {
        return Err(CoreError::invalid_command(
            "agent context path must not be empty",
        ));
    }
    Ok(())
}
