//! Subagent effect and Turn-outcome projection.

use crate::server::{AgentResultEntry, AgentResultOutcome, HistoryEntry, MessageContent};
use serde_json::Value;

pub(super) fn is_effect(entry: &HistoryEntry) -> bool {
    matches!(entry, HistoryEntry::Effect(effect) if effect.is_subagent())
}

pub(super) struct Notification {
    pub output: String,
    agent_name: Option<String>,
    child_session_id: Option<String>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum EffectMatch {
    ChildSession,
    AgentName,
}

/// A subagent outcome whose answer attaches to the effect that started it.
/// A failed or cancelled result stays a row of its own: the user must see it.
pub(super) fn notification(entry: &HistoryEntry) -> Option<Notification> {
    match entry {
        HistoryEntry::AgentResult(result) => completed_result(result),
        _ => runtime_notification(entry),
    }
}

fn completed_result(result: &AgentResultEntry) -> Option<Notification> {
    if result.outcome != AgentResultOutcome::Completed {
        return None;
    }
    Some(Notification {
        output: result.output.clone().unwrap_or_default(),
        agent_name: Some(result.agent_name().to_owned()),
        child_session_id: result.child_session_id.clone(),
    })
}

/// Harness 0.4.x runtime-message format; unknown shapes remain user messages (ADR 0014).
fn runtime_notification(entry: &HistoryEntry) -> Option<Notification> {
    let HistoryEntry::Message(message) = entry else {
        return None;
    };
    if message.role != "user" || message.source.as_deref() != Some("harness") {
        return None;
    }
    let texts = message
        .content
        .iter()
        .filter_map(|block| match block {
            MessageContent::Text { text } => Some(text.as_str()),
            _ => None,
        })
        .collect::<Vec<_>>();
    let raw = texts
        .first()?
        .strip_prefix("Runtime notification:")?
        .trim_start();
    let (payload, inline_output) = raw.split_once("\n\n").unwrap_or((raw, ""));
    let value: Value = serde_json::from_str(payload).ok()?;
    if value.pointer("/source/type").and_then(Value::as_str) != Some("subagent") {
        return None;
    }
    let mut output = Vec::new();
    if !inline_output.trim().is_empty() {
        output.push(inline_output);
    }
    output.extend(
        texts
            .into_iter()
            .skip(1)
            .filter(|text| !text.trim().is_empty()),
    );
    if output.is_empty() {
        if let Some(message) = value.get("message").and_then(Value::as_str) {
            output.push(message);
        }
    }
    let child_session_id = value
        .get("id")
        .and_then(Value::as_str)
        .and_then(|id| id.strip_prefix("subagent:"))
        .and_then(|id| id.split(':').next())
        .map(str::to_owned);
    let agent_name = value
        .pointer("/source/agent_name")
        .and_then(Value::as_str)
        .map(str::to_owned);
    Some(Notification {
        output: output.join("\n\n"),
        agent_name,
        child_session_id,
    })
}

/// Whether `entry` is a row for the notified subagent's Turn that ended early:
/// the effects before it already had their outcome, so a later answer belongs
/// to the effect that resumed the subagent.
pub(super) fn ended_early_for(entry: &HistoryEntry, notification: &Notification) -> bool {
    let HistoryEntry::AgentResult(result) = entry else {
        return false;
    };
    if !result.ended_early() {
        return false;
    }
    match (
        result.child_session_id.as_deref(),
        notification.child_session_id.as_deref(),
    ) {
        (Some(ended), Some(notified)) => ended == notified,
        _ => notification.agent_name.as_deref() == Some(result.agent_name()),
    }
}

pub(super) fn effect_match(
    raw: &Value,
    entry: &HistoryEntry,
    notification: &Notification,
) -> Option<EffectMatch> {
    if !is_effect(entry) {
        return None;
    }
    let effect_child = raw
        .pointer("/detail/childSessionId")
        .and_then(Value::as_str);
    let notified_child = notification.child_session_id.as_deref();
    if let (Some(effect), Some(notified)) = (effect_child, notified_child) {
        return (effect == notified).then_some(EffectMatch::ChildSession);
    }
    effect_agent_name(raw)
        .zip(notification.agent_name.as_deref())
        .filter(|(effect, notified)| effect == notified)
        .map(|_| EffectMatch::AgentName)
}

/// The subagent an effect addresses: by spawn name, message input, or path.
fn effect_agent_name(raw: &Value) -> Option<&str> {
    [
        "/detail/agentName",
        "/detail/input/agentName",
        "/detail/input/agent",
    ]
    .into_iter()
    .find_map(|pointer| raw.pointer(pointer).and_then(Value::as_str))
    .or_else(|| {
        raw.pointer("/detail/input/agent_path")
            .and_then(Value::as_str)
            .map(|path| path.rsplit('/').next().unwrap_or(path))
    })
}
