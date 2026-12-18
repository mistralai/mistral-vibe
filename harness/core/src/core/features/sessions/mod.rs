//! Session tools: the model lists the Sessions it can read and reads their
//! conversations, through `tools.sessions.list` and `tools.sessions.read`.
//!
//! Core owns the tools' names, schemas and argument validation. The Runtime
//! builds the results from the Host's Session list, under the access rules in
//! `spec/README.md`.

mod settings;
mod tools;

pub(crate) use settings::Mode;
pub(crate) use tools::{ToolName, tools};

pub(crate) const NAMESPACE: &str = "sessions";
pub(crate) const SEARCH_DESCRIPTION: &str = "Tools to list Sessions and read their conversations.";
