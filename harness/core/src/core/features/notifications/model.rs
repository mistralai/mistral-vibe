use serde::Deserialize;
use serde::Serialize;

use crate::core::wire::content::ContentBlock;
use crate::core::wire::message::UnknownFields;

/// Each variant keeps the fields a newer build wrote on its source object (`unknown`), so a
/// checkpoint writes them back. The wire form never carries them.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum NotificationSource {
    /// A message from another agent that arrived while this agent had no Turn to receive it.
    AgentMessage {
        sender_agent_path: String,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    AgentResult {
        sender_agent_path: String,
        termination: crate::core::helpers::AgentResultTermination,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    BackgroundProcess {
        process_id: String,
        status: ProcessTerminalStatus,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        exit_code: Option<i32>,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    Subagent {
        agent_name: String,
        status: SubagentNotificationStatus,
        #[serde(skip)]
        unknown: UnknownFields,
    },
    AsyncTool {
        call_id: String,
        status: AsyncToolNotificationStatus,
        #[serde(skip)]
        unknown: UnknownFields,
    },
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ProcessTerminalStatus {
    Completed,
    Failed,
    Stopped,
    Orphaned,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SubagentNotificationStatus {
    Completed,
    Failed,
    Interrupted,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum AsyncToolNotificationStatus {
    Completed,
    Failed,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum NotificationLevel {
    Info,
    Warning,
    Error,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct Notification {
    pub id: String,
    pub source: NotificationSource,
    pub level: NotificationLevel,
    pub message: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub content: Vec<ContentBlock>,
    /// Fields a newer build wrote on the notification object, kept for a checkpoint to write back.
    #[serde(skip)]
    pub unknown: UnknownFields,
}
