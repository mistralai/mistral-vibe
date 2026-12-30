//! Where a `callback/call` is answered, the `callback/result` outputs, and which callbacks settled.

use std::collections::HashSet;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use super::{ApprovalDecisionType, ApprovalDetail, UserQuestionResult};

/// The callback to answer; `session_id` is missing when an older server omits it (ADR 0014).
#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CallbackAddress {
    #[serde(default)]
    pub callback_id: String,
    #[serde(default)]
    pub session_id: Option<String>,
}

impl CallbackAddress {
    /// The address of a `callback/call`'s `callback` object.
    pub fn parse(callback: &Value) -> Option<Self> {
        Self::deserialize(callback)
            .ok()
            .filter(|address| !address.callback_id.is_empty())
    }

    /// The `callback/result` params; `fallback_session` is used only when the server omitted the session.
    pub fn result_params(
        &self,
        fallback_session: Option<&str>,
        output: &CallbackOutput,
    ) -> Option<Value> {
        let session_id = self
            .session_id
            .as_deref()
            .filter(|id| !id.is_empty())
            .or(fallback_session)
            .filter(|id| !id.is_empty())?;
        Some(json!({
            "sessionId": session_id,
            "result": {"callbackId": self.callback_id, "output": output},
        }))
    }
}

/// A history entry the server no longer holds open, read as a callback that settled.
pub struct SettledCallback<'a> {
    pub callback_id: &'a str,
    /// Its `state`, absent when only `generationStatus` says it settled.
    pub state: Option<&'a Value>,
    status: Option<&'a str>,
}

impl<'a> SettledCallback<'a> {
    /// Read an added or stored `entry`, else the `history/entryUpdated` `params` patch.
    pub fn read(entry: Option<&'a Value>, params: &'a Value) -> Option<Self> {
        let callback_id = entry
            .and_then(|value| value.get("callbackId"))
            .and_then(Value::as_str)
            .or_else(|| params.get("entryId").and_then(Value::as_str))?;
        let state = entry
            .and_then(|value| value.get("state"))
            .or_else(|| patch_value(params, "/state"));
        // A diffed patch replaces the status alone.
        let status = state
            .and_then(|value| value.get("status"))
            .or_else(|| patch_value(params, "/state/status"))
            .and_then(Value::as_str);
        let completed = entry
            .and_then(|value| value.get("generationStatus"))
            .and_then(Value::as_str)
            == Some("completed")
            || patch_value(params, "/generationStatus").and_then(Value::as_str)
                == Some("completed")
            || status.is_some_and(|status| status != "open");
        completed.then_some(Self {
            callback_id,
            state,
            status,
        })
    }

    /// `answered`, `cancelled` or `expired`, when the state or the patch says.
    pub fn status(&self) -> Option<&'a str> {
        self.status
    }
}

/// The ids of a snapshot's `activeCallbacks` that are still open.
pub fn open_callback_ids(active_callbacks: &[Value]) -> HashSet<&str> {
    active_callbacks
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
        .collect()
}

fn patch_value<'a>(params: &'a Value, path: &str) -> Option<&'a Value> {
    params.get("patch")?.as_array()?.iter().find_map(|op| {
        (op.get("path").and_then(Value::as_str) == Some(path)).then(|| op.get("value"))?
    })
}

/// A `callback/result` output, one variant per advertised callback kind.
#[derive(Debug, Clone, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum CallbackOutput {
    Approval {
        decision: ApprovalDecision,
        feedback: Option<String>,
    },
    UserInput {
        result: UserQuestionResult,
    },
}

#[derive(Debug, Clone, Copy, Serialize)]
pub struct ApprovalDecision {
    #[serde(rename = "type")]
    pub kind: ApprovalDecisionType,
    #[serde(
        rename = "allowOutsideDefaultScope",
        skip_serializing_if = "std::ops::Not::not"
    )]
    pub allow_outside_default_scope: bool,
}

impl CallbackOutput {
    pub fn approval(decision: ApprovalDecisionType) -> Self {
        Self::Approval {
            decision: ApprovalDecision {
                kind: decision,
                allow_outside_default_scope: false,
            },
            feedback: None,
        }
    }

    pub fn approval_for(detail: &ApprovalDetail, decision: ApprovalDecisionType) -> Self {
        let allow_outside_default_scope = detail.is_outside_default_scope()
            && detail.resolved_path().is_some()
            && decision == ApprovalDecisionType::Approve;
        Self::Approval {
            decision: ApprovalDecision {
                kind: decision,
                allow_outside_default_scope,
            },
            feedback: None,
        }
    }

    /// The headless answer to a callback of `kind`, or `None` for an unadvertised kind.
    pub fn denial(kind: &str) -> Option<Self> {
        match kind {
            "approval" => Some(Self::approval(ApprovalDecisionType::Deny)),
            "user_input" => Some(Self::UserInput {
                result: UserQuestionResult {
                    answers: Vec::new(),
                    cancelled: true,
                },
            }),
            _ => None,
        }
    }
}
