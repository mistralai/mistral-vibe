//! Dismissing tool approvals closed or expired on the server.

use std::collections::HashSet;

use serde_json::Value;

use crate::app::App;
use crate::commands::submission::new_message_id;
use crate::transcript::local;

use super::show_pending;

pub fn on_history_entry_updated(app: &mut App, entry: Option<&Value>, params: &Value) {
    let Some(callback_id) = entry
        .and_then(|value| value.get("callbackId"))
        .and_then(Value::as_str)
        .or_else(|| params.get("entryId").and_then(Value::as_str))
    else {
        return;
    };
    let state = entry
        .and_then(|value| value.get("state"))
        .or_else(|| patch_value(params, "/state"));
    let completed = entry
        .and_then(|value| value.get("generationStatus"))
        .and_then(Value::as_str)
        == Some("completed")
        || patch_value(params, "/generationStatus").and_then(Value::as_str) == Some("completed")
        || state
            .and_then(|value| value.get("status"))
            .and_then(Value::as_str)
            .is_some_and(|status| status != "open");
    if !completed {
        return;
    }
    let is_approval_entry = entry
        .and_then(|value| value.pointer("/detail/kind"))
        .and_then(Value::as_str)
        == Some("approval");
    let was_known_approval = app.approval.is_closed(callback_id);
    let dismissed = dismiss_by_id(app, callback_id);
    if !is_approval_entry && dismissed.is_none() && !was_known_approval {
        return;
    }
    let tool = dismissed
        .as_ref()
        .map(|cb| cb.detail.effect.tool_name.as_str())
        .filter(|name| !name.is_empty())
        .or_else(|| {
            entry
                .and_then(|value| value.pointer("/detail/effect/toolName"))
                .and_then(Value::as_str)
        })
        .filter(|name| !name.is_empty())
        .or_else(|| app.approval.recent_tool_name(callback_id))
        .unwrap_or("tool")
        .to_owned();
    app.approval.remember_closed(callback_id, &tool);
    if state
        .and_then(|value| value.get("status"))
        .and_then(Value::as_str)
        == Some("expired")
        && app.approval.claim_expired_notice(callback_id)
    {
        let reason = state
            .and_then(|value| value.get("reason"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let notice = expired_notice(&tool, reason);
        local::add_command_warning(&mut app.view.transcript, &new_message_id(), &notice);
    }
}

pub fn reconcile_snapshot(app: &mut App, session_id: &str, active_callbacks: &[Value]) {
    let open_ids: HashSet<&str> = active_callbacks
        .iter()
        .filter(|cb| {
            cb.pointer("/state/status")
                .and_then(Value::as_str)
                .is_none_or(|status| status == "open")
        })
        .filter_map(|cb| {
            cb.get("callbackId")
                .or_else(|| cb.get("id"))
                .and_then(Value::as_str)
        })
        .collect();

    app.approval.retain_pending(|cb| {
        cb.address.session_id.as_deref().unwrap_or(session_id) != session_id
            || open_ids.contains(cb.address.callback_id.as_str())
    });

    let drop_active = app.approval.active.as_ref().is_some_and(|cb| {
        cb.address.session_id.as_deref().unwrap_or(session_id) == session_id
            && !open_ids.contains(cb.address.callback_id.as_str())
    });
    if drop_active {
        close_active(app);
    } else {
        clear_action_required_if_idle(app);
    }
}

pub(super) fn close_active(app: &mut App) -> Option<crate::server::ApprovalCallback> {
    let callback = app.approval.finish_active()?;
    crate::selection::clear_region(app, crate::selection::RegionId::BottomApp);
    if app.approval.has_pending() {
        show_pending(app);
    } else {
        clear_action_required_if_idle(app);
    }
    Some(callback)
}

/// Drop the approvals of the sessions `gone` names, unanswered: resuming their session delivers them again. True when any dropped.
pub fn dismiss_sessions(app: &mut App, gone: impl Fn(Option<&str>) -> bool) -> bool {
    let queued = app.approval.pending_len();
    app.approval
        .retain_pending(|cb| !gone(cb.address.session_id.as_deref()));
    let mut dropped = app.approval.pending_len() != queued;
    if app
        .approval
        .active
        .as_ref()
        .is_some_and(|cb| gone(cb.address.session_id.as_deref()))
    {
        app.approval.drop_active();
        crate::selection::clear_region(app, crate::selection::RegionId::BottomApp);
        dropped = true;
    }
    show_pending(app);
    clear_action_required_if_idle(app);
    dropped
}

fn clear_action_required_if_idle(app: &mut App) {
    if !app.callback_waiting() {
        app.view.loading.end_action_required();
    }
}

fn dismiss_by_id(app: &mut App, callback_id: &str) -> Option<crate::server::ApprovalCallback> {
    if app
        .approval
        .active
        .as_ref()
        .is_some_and(|cb| cb.address.callback_id == callback_id)
    {
        return close_active(app);
    }
    let removed = app.approval.remove_pending(callback_id);
    if removed.is_some() {
        clear_action_required_if_idle(app);
    }
    removed
}

fn patch_value<'a>(params: &'a Value, path: &str) -> Option<&'a Value> {
    params.get("patch")?.as_array()?.iter().find_map(|op| {
        (op.get("path").and_then(Value::as_str) == Some(path)).then(|| op.get("value"))?
    })
}

fn expired_notice(tool: &str, reason: &str) -> String {
    const PREFIX: &str = "Tool approval timed out after ";
    if let Some(rest) = reason.strip_prefix(PREFIX) {
        if let Some((duration, _)) = rest.split_once(':') {
            let duration = duration.trim();
            if !duration.is_empty() {
                return format!("Approval timed out after {duration}: {tool} was denied");
            }
        }
    }
    format!("Approval timed out: {tool} was denied")
}
