//! Tool-approval callback wire types.

use std::collections::HashMap;

use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalCallback {
    #[serde(flatten)]
    pub address: super::CallbackAddress,
    #[serde(default)]
    pub detail: ApprovalDetail,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalDetail {
    #[serde(default)]
    pub effect: ApprovalEffect,
    #[serde(default)]
    pub required_permissions: Vec<RequiredPermission>,
    #[serde(default)]
    pub choices: Vec<String>,
    #[serde(default)]
    pub reason: Option<String>,
    /// Keyed by the remembering answer's wire name.
    #[serde(default)]
    pub grant_scopes: HashMap<String, Vec<GrantScope>>,
    #[serde(default)]
    pub resolved_path: Option<String>,
    #[serde(default)]
    pub outside_default_scope: Option<bool>,
}

impl ApprovalDetail {
    pub fn is_outside_default_scope(&self) -> bool {
        self.outside_default_scope == Some(true)
    }

    pub fn resolved_path(&self) -> Option<&str> {
        self.resolved_path
            .as_deref()
            .filter(|path| !path.is_empty())
    }
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct GrantScope {
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub subject: Option<String>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalEffect {
    #[serde(default)]
    pub tool_name: String,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub input: Value,
    #[serde(default)]
    pub display: ApprovalDisplay,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalDisplay {
    #[serde(default)]
    pub status_text: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default, rename_all = "camelCase")]
pub struct RequiredPermission {
    pub scope: String,
    pub invocation_pattern: String,
    pub path_scope_root: Option<String>,
    pub secret: bool,
    pub label: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalDecisionType {
    Approve,
    ApproveForSession,
    ApprovePermanently,
    Deny,
}
