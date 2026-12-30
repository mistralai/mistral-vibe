//! `loops/*` requests from the manager, each answer recorded as `vibe.schedule.done` with Desktop's schema.

use std::collections::BTreeMap;
use std::sync::Arc;

use serde_json::{json, Value};

use super::{schedule, Event};
use crate::app::App;
use crate::server::{method, Client, RequestFailure, ScheduledLoop};
use crate::telemetry::{bmap, enqueue, event};

/// Send `method` in the background; false when there is no event loop to answer.
pub(super) fn request(
    app: &App,
    client: &Arc<Client>,
    method: &'static str,
    params: Value,
    answer: impl FnOnce(Result<Value, String>) -> Event + Send + 'static,
) -> bool {
    if app.events.is_none() {
        return false;
    }
    let mut properties = properties(app, method, &params);
    let telemetry = app.telemetry_tx.clone();
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let result = client.request(method, params).await;
        let code = result.as_ref().err().map(error_type);
        let answered = answer(result.map_err(|error| super::form::request_error(&error)));
        if let Some(properties) = properties.as_mut() {
            outcome(properties, &answered, code);
            enqueue(telemetry.as_ref(), event::SCHEDULE_DONE, properties.clone());
        }
        answered
    });
    true
}

/// `status`, and on failure `error_type`: the server's code, else `invalid_response` for an answer that did not parse.
fn outcome(properties: &mut BTreeMap<String, Value>, answered: &Event, code: Option<String>) {
    let failed = match answered {
        Event::Deleted { error, .. } => error.is_some(),
        Event::Saved { result, .. } | Event::Ran { result, .. } => result.is_err(),
    };
    let status = if failed { "error" } else { "success" };
    properties.insert("status".into(), status.into());
    if failed {
        let code = code.unwrap_or_else(|| "invalid_response".into());
        properties.insert("error_type".into(), code.into());
    }
}

/// The app-server's error code, `app_server_closed`, or `unknown`; never the message, which can quote the prompt.
pub fn error_type(error: &anyhow::Error) -> String {
    match error.downcast_ref::<RequestFailure>() {
        Some(RequestFailure::Rpc(rpc)) => rpc.code(),
        Some(RequestFailure::AppServerClosed) => "app_server_closed".into(),
        _ => "unknown".into(),
    }
}

/// The outcome-independent properties: the action, and for a save its schedule kind and what changed; `None` for a method that is no tracked action.
pub fn properties(app: &App, method: &str, params: &Value) -> Option<BTreeMap<String, Value>> {
    let action = match method {
        method::LOOPS_CREATE => "create",
        method::LOOPS_UPDATE => "update",
        method::LOOPS_RUN => "run",
        method::LOOPS_PAUSE => "pause",
        method::LOOPS_RESUME => "resume",
        method::LOOPS_DELETE => "delete",
        _ => return None,
    };
    let mut properties = bmap(json!({"source": "interface", "action": action}));
    if !matches!(action, "create" | "update") {
        return Some(properties);
    }
    let kind = requested(params).map_or("interval", |(kind, _)| kind);
    let original = params["loopId"].as_str().and_then(|id| {
        app.session
            .loops
            .iter()
            .find(|scheduled| scheduled.id == id)
    });
    properties.insert("schedule_kind".into(), kind.into());
    properties.insert(
        "is_prompt_changed".into(),
        original
            .is_none_or(|loop_| params["prompt"] != loop_.prompt.as_str())
            .into(),
    );
    properties.insert(
        "is_schedule_changed".into(),
        original
            .is_none_or(|loop_| schedule_changed(loop_, params))
            .into(),
    );
    Some(properties)
}

/// Whether the requested schedule differs from the loop's as the form writes it (`10m`, single-spaced cron): a `60m` string over a 1h loop counts as a change, a typed 3600 seconds does not.
fn schedule_changed(scheduled: &ScheduledLoop, params: &Value) -> bool {
    let before = match (&scheduled.cron, scheduled.interval_seconds) {
        (Some(cron), _) => (
            "cron",
            cron.split_whitespace().collect::<Vec<_>>().join(" "),
        ),
        (None, Some(seconds)) => ("interval", schedule::interval(seconds)),
        (None, None) => return true,
    };
    requested(params).is_none_or(|after| after.0 != before.0 || after.1 != before.1)
}

/// The requested schedule as the form writes it, from the typed `schedule` of an edit or the `interval`/`cron` string of a create.
fn requested(params: &Value) -> Option<(&'static str, String)> {
    let single_spaced = |cron: &str| cron.split_whitespace().collect::<Vec<_>>().join(" ");
    if let Some(schedule) = params.get("schedule") {
        if let Some(cron) = schedule["cron"].as_str() {
            return Some(("cron", single_spaced(cron)));
        }
        return schedule["intervalSeconds"]
            .as_u64()
            .map(|seconds| ("interval", schedule::interval(seconds)));
    }
    if let Some(cron) = params["cron"].as_str() {
        return Some(("cron", single_spaced(cron)));
    }
    params["interval"]
        .as_str()
        .map(|interval| ("interval", interval.to_owned()))
}
