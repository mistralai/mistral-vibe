//! `@` mention telemetry helpers.

use std::collections::BTreeMap;

use serde_json::{json, Value};

use crate::app::App;

use super::{bmap, enqueue, event, record, TelemetrySender};

/// The `@` mention event, queued once the prompt runs.
pub fn at_mention_inserted(app: &App, mentions: Option<&Value>, message_id: &str) {
    if let Some(properties) = mention_properties(mentions, message_id) {
        record(app, event::AT_MENTION_INSERTED, properties);
    }
}

/// `mentions` (the prompt's `MentionStats`) counting `plugins` plugin chips as
/// `plugin` mentions too; counts only, never names.
pub fn with_plugin_mentions(mentions: Option<&Value>, plugins: usize) -> Option<Value> {
    if plugins == 0 {
        return mentions.cloned();
    }
    let mut stats = mentions
        .filter(|stats| stats.is_object())
        .cloned()
        .unwrap_or_else(|| json!({}));
    let count = stats.get("count").and_then(Value::as_u64).unwrap_or(0);
    stats["count"] = json!(count + plugins as u64);
    if !stats.get("contextTypes").is_some_and(Value::is_object) {
        stats["contextTypes"] = json!({});
    }
    let types = &mut stats["contextTypes"];
    let before = types.get("plugin").and_then(Value::as_u64).unwrap_or(0);
    types["plugin"] = json!(before + plugins as u64);
    Some(stats)
}

/// `at_mention_inserted` for async effects that start the turn themselves.
pub fn record_mentions(tx: Option<&TelemetrySender>, mentions: Option<&Value>, message_id: &str) {
    if let Some(properties) = mention_properties(mentions, message_id) {
        enqueue(tx, event::AT_MENTION_INSERTED, properties);
    }
}

/// `vibe.at_mention_inserted` properties; `None` at zero mentions.
pub fn mention_properties(
    mentions: Option<&Value>,
    message_id: &str,
) -> Option<BTreeMap<String, Value>> {
    let mentions = mentions?;
    let count = mentions.get("count").and_then(Value::as_u64).unwrap_or(0);
    if count == 0 {
        return None;
    }
    let extensions = mentions.get("fileExtensions").filter(|value| {
        value
            .as_object()
            .is_some_and(|extensions| !extensions.is_empty())
    });
    Some(bmap(json!({
        "nb_mentions": count,
        "context_types": mentions.get("contextTypes"),
        "file_extensions": extensions,
        "message_id": message_id,
    })))
}
