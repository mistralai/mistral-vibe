use serde::Deserialize;
use serde::Serialize;
use serde_json::Value;

use crate::core::wire::content::ContentBlock;
use crate::core::wire::message::UnknownFields;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ToolKind {
    External,
    Internal,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct ToolFunction {
    pub name: String,
    pub arguments: Value,
    #[serde(skip)]
    pub(crate) unknown: UnknownFields,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum ToolState {
    #[serde(rename = "pending_tool")]
    Pending {
        kind: ToolKind,
        id: String,
        function: ToolFunction,
    },
    #[serde(rename = "resolved_tool")]
    Resolved {
        kind: ToolKind,
        id: String,
        function: ToolFunction,
        result: Value,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        content: Vec<ContentBlock>,
        /// The saved internal outcome or settled external execution, never sent to JavaScript.
        #[serde(skip)]
        unknown: UnknownFields,
    },
    #[serde(rename = "rejected_tool")]
    Rejected {
        kind: ToolKind,
        id: String,
        function: ToolFunction,
        error: Value,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        content: Vec<ContentBlock>,
        /// The saved internal outcome or settled external execution, never sent to JavaScript.
        #[serde(skip)]
        unknown: UnknownFields,
    },
}

impl ToolState {
    pub(crate) fn id(&self) -> &str {
        match self {
            Self::Pending { id, .. } | Self::Resolved { id, .. } | Self::Rejected { id, .. } => id,
        }
    }
}

/// The operation outlives its pending and settled states. Its own checkpoint
/// fields survive settlement, but never enter the JavaScript replay state.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(transparent)]
pub(crate) struct ToolStateItem {
    pub(crate) state: ToolState,
    #[serde(skip)]
    pub(crate) unknown: UnknownFields,
}

impl From<ToolState> for ToolStateItem {
    fn from(state: ToolState) -> Self {
        Self {
            state,
            unknown: UnknownFields::new(),
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct PartialEvaluation {
    pub code: String,
    #[serde(default)]
    pub input: Value,
    #[serde(default)]
    pub tool_state: Vec<ToolStateItem>,
}
