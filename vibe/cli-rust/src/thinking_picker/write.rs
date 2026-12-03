//! The `config/model/write` requests of a `/model` or `/thinking` pick, and the task that sends them.

use std::collections::BTreeMap;
use std::sync::Arc;

use serde_json::{json, Value};

use super::{Event, ModelPick};
use crate::app::App;
use crate::config_write::{self, Scope};
use crate::server::Client;

/// The `config/model/write` requests of a pick, each with what it sets: one per scope, the model's first.
pub(super) fn model_writes(
    pick: Option<&ModelPick>,
    level: Option<&str>,
    scope: Scope,
) -> Vec<(Value, String)> {
    let mut writes: Vec<(Scope, Value, String)> = Vec::new();
    if let Some(pick) = pick {
        let what = format!("model {}", model_label(pick));
        writes.push((pick.scope, json!({"modelAlias": pick.alias}), what));
    }
    if let Some(level) = level {
        let what = format!("thinking {level}");
        match writes.last_mut() {
            Some((same, write, label)) if *same == scope => {
                write["reasoningEffort"] = json!(level);
                *label = format!("{label}, {what}");
            }
            _ => writes.push((scope, json!({"reasoningEffort": level}), what)),
        }
    }
    writes
        .into_iter()
        .map(|(scope, mut write, what)| {
            if scope == Scope::Session {
                write["sessionOnly"] = json!(true);
            }
            (write, what)
        })
        .collect()
}

fn model_label(pick: &ModelPick) -> &str {
    match pick.alias.as_str() {
        crate::model_picker::UNPINNED_ACTIVE_MODEL => "Default",
        alias => alias,
    }
}

/// Write the pick, which applies it: no idle-only `config/reload` follows for a new turn to refuse.
/// It goes through `config/model/write`, which a running turn parks; `ops` only serve a server without it.
pub(super) fn commit(
    app: &mut App,
    client: &Arc<Client>,
    (ops, writes): (Vec<Value>, Vec<(Value, String)>),
    reason: &'static str,
    selections: Vec<BTreeMap<String, Value>>,
) {
    if ops.is_empty() {
        return;
    }
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let client = client.clone();
    let telemetry = app.telemetry_tx.clone();
    let (picks, whats): (Vec<Value>, Vec<String>) = writes.into_iter().unzip();
    crate::ui_event::spawn(app, async move {
        let written =
            crate::model_enforcement::write(&client, &session_id, picks, ops, reason).await;
        // Recorded once the session takes the write, a parked one included; a partial one records the model.
        let recorded = |selection: &BTreeMap<String, Value>| match &written {
            Ok(_) => true,
            Err(stopped) => {
                stopped.landed > 0 && selection.get("selection_type") == Some(&json!("model"))
            }
        };
        for properties in selections.into_iter().filter(recorded) {
            let name = crate::telemetry::event::MODEL_SELECTION_SELECTED;
            crate::telemetry::enqueue(telemetry.as_ref(), name, properties);
        }
        let done = |answer: Value, what: String| match config_write::is_parked(&answer) {
            true => Event::Parked(answer),
            false => Event::Applied(answer, format!("Applied: {what}.")),
        };
        let stopped = match written {
            Ok(answer) => return done(answer, whats.join(", ")),
            Err(stopped) => stopped,
        };
        let failed = whats.get(stopped.landed..).unwrap_or_default().join(", ");
        let failed = format!("Failed to apply: {failed} — {}", stopped.error);
        match stopped.landed {
            0 => Event::Failed(failed),
            landed => Event::Partly(
                Box::new(done(stopped.answer, whats[..landed].join(", "))),
                failed,
            ),
        }
    });
}
