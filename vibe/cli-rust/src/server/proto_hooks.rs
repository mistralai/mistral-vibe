//! Wire types for the `hooks/*` methods `/hooks` browses and edits with.

use serde::{Deserialize, Serialize};

/// One `[[hooks]]` entry, as `hooks.toml` writes it.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HookEntry {
    pub name: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub command: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub r#match: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub timeout: Option<f64>,
    #[serde(default)]
    pub strict: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
}

/// A hooks file a session reads: `managed`, `project`, `user`, `project_plugin` or `user_plugin`.
#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HookFile {
    pub scope: String,
    pub path: String,
    #[serde(default)]
    pub exists: bool,
    #[serde(default)]
    pub version: String,
    #[serde(default)]
    pub editable: bool,
    #[serde(default)]
    pub problem: Option<String>,
    #[serde(default)]
    pub plugin: Option<String>,
    #[serde(default)]
    pub hooks: Vec<HookEntry>,
}

/// `hooks/list`, `hooks/save` and `hooks/delete` response, files in the order their hooks run.
#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HooksList {
    #[serde(default)]
    pub files: Vec<HookFile>,
    #[serde(default)]
    pub untrusted_project_file: Option<String>,
}
