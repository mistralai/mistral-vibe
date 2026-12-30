use serde::{Deserialize, Serialize};

use super::CheckpointContent;
use super::agent_result::CheckpointAgentResultTermination;
use crate::core::features::notifications::Notification;
use crate::core::features::notifications::{
    AsyncToolNotificationStatus, NotificationLevel, NotificationSource, ProcessTerminalStatus,
    SubagentNotificationStatus,
};
use crate::core::wire::message::UnknownFields;

/// The kind that earlier checkpoints record for queued agent input. Only messages are queued
/// now, so a saved queued task restores as a message from the same sender.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum SavedAgentMessageKind {
    Task,
    Message,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum CheckpointProcessTerminalStatus {
    Completed,
    Failed,
    Stopped,
    Orphaned,
}

impl CheckpointProcessTerminalStatus {
    fn capture(status: &ProcessTerminalStatus) -> Self {
        match status {
            ProcessTerminalStatus::Completed => Self::Completed,
            ProcessTerminalStatus::Failed => Self::Failed,
            ProcessTerminalStatus::Stopped => Self::Stopped,
            ProcessTerminalStatus::Orphaned => Self::Orphaned,
        }
    }

    fn restore(self) -> ProcessTerminalStatus {
        match self {
            Self::Completed => ProcessTerminalStatus::Completed,
            Self::Failed => ProcessTerminalStatus::Failed,
            Self::Stopped => ProcessTerminalStatus::Stopped,
            Self::Orphaned => ProcessTerminalStatus::Orphaned,
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum CheckpointSubagentNotificationStatus {
    Completed,
    Failed,
    Interrupted,
}

impl CheckpointSubagentNotificationStatus {
    fn capture(status: &SubagentNotificationStatus) -> Self {
        match status {
            SubagentNotificationStatus::Completed => Self::Completed,
            SubagentNotificationStatus::Failed => Self::Failed,
            SubagentNotificationStatus::Interrupted => Self::Interrupted,
        }
    }

    fn restore(self) -> SubagentNotificationStatus {
        match self {
            Self::Completed => SubagentNotificationStatus::Completed,
            Self::Failed => SubagentNotificationStatus::Failed,
            Self::Interrupted => SubagentNotificationStatus::Interrupted,
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum CheckpointAsyncToolNotificationStatus {
    Completed,
    Failed,
}

impl CheckpointAsyncToolNotificationStatus {
    fn capture(status: &AsyncToolNotificationStatus) -> Self {
        match status {
            AsyncToolNotificationStatus::Completed => Self::Completed,
            AsyncToolNotificationStatus::Failed => Self::Failed,
        }
    }

    fn restore(self) -> AsyncToolNotificationStatus {
        match self {
            Self::Completed => AsyncToolNotificationStatus::Completed,
            Self::Failed => AsyncToolNotificationStatus::Failed,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
enum CheckpointNotificationSource {
    AgentMessage {
        sender_agent_path: String,
        #[serde(default, skip_serializing)]
        kind: Option<SavedAgentMessageKind>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    AgentResult {
        sender_agent_path: String,
        termination: CheckpointAgentResultTermination,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    BackgroundProcess {
        process_id: String,
        status: CheckpointProcessTerminalStatus,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        exit_code: Option<i32>,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Subagent {
        agent_name: String,
        status: CheckpointSubagentNotificationStatus,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    AsyncTool {
        call_id: String,
        status: CheckpointAsyncToolNotificationStatus,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointNotificationSource {
    fn capture(source: &NotificationSource) -> Self {
        match source {
            NotificationSource::AgentMessage {
                sender_agent_path,
                unknown,
            } => Self::AgentMessage {
                sender_agent_path: sender_agent_path.clone(),
                kind: None,
                unknown: unknown.clone(),
            },
            NotificationSource::AgentResult {
                sender_agent_path,
                termination,
                unknown,
            } => Self::AgentResult {
                sender_agent_path: sender_agent_path.clone(),
                termination: CheckpointAgentResultTermination::capture(termination),
                unknown: unknown.clone(),
            },
            NotificationSource::BackgroundProcess {
                process_id,
                status,
                exit_code,
                unknown,
            } => Self::BackgroundProcess {
                process_id: process_id.clone(),
                status: CheckpointProcessTerminalStatus::capture(status),
                exit_code: *exit_code,
                unknown: unknown.clone(),
            },
            NotificationSource::Subagent {
                agent_name,
                status,
                unknown,
            } => Self::Subagent {
                agent_name: agent_name.clone(),
                status: CheckpointSubagentNotificationStatus::capture(status),
                unknown: unknown.clone(),
            },
            NotificationSource::AsyncTool {
                call_id,
                status,
                unknown,
            } => Self::AsyncTool {
                call_id: call_id.clone(),
                status: CheckpointAsyncToolNotificationStatus::capture(status),
                unknown: unknown.clone(),
            },
        }
    }

    fn restore(self) -> NotificationSource {
        match self {
            Self::AgentMessage {
                sender_agent_path,
                kind: _,
                unknown,
            } => NotificationSource::AgentMessage {
                sender_agent_path,
                unknown,
            },
            Self::AgentResult {
                sender_agent_path,
                termination,
                unknown,
            } => NotificationSource::AgentResult {
                sender_agent_path,
                termination: termination.restore(),
                unknown,
            },
            Self::BackgroundProcess {
                process_id,
                status,
                exit_code,
                unknown,
            } => NotificationSource::BackgroundProcess {
                process_id,
                status: status.restore(),
                exit_code,
                unknown,
            },
            Self::Subagent {
                agent_name,
                status,
                unknown,
            } => NotificationSource::Subagent {
                agent_name,
                status: status.restore(),
                unknown,
            },
            Self::AsyncTool {
                call_id,
                status,
                unknown,
            } => NotificationSource::AsyncTool {
                call_id,
                status: status.restore(),
                unknown,
            },
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
enum CheckpointNotificationLevel {
    Info,
    Warning,
    Error,
}

impl CheckpointNotificationLevel {
    fn capture(level: &NotificationLevel) -> Self {
        match level {
            NotificationLevel::Info => Self::Info,
            NotificationLevel::Warning => Self::Warning,
            NotificationLevel::Error => Self::Error,
        }
    }

    fn restore(self) -> NotificationLevel {
        match self {
            Self::Info => NotificationLevel::Info,
            Self::Warning => NotificationLevel::Warning,
            Self::Error => NotificationLevel::Error,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(in crate::core::checkpoint::v1) struct CheckpointNotification {
    id: String,
    source: CheckpointNotificationSource,
    level: CheckpointNotificationLevel,
    message: String,
    #[serde(default, skip_serializing_if = "CheckpointContent::is_empty")]
    content: CheckpointContent,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointNotification {
    pub(in crate::core::checkpoint::v1) fn capture(notification: &Notification) -> Self {
        Self {
            id: notification.id.clone(),
            source: CheckpointNotificationSource::capture(&notification.source),
            level: CheckpointNotificationLevel::capture(&notification.level),
            message: notification.message.clone(),
            content: CheckpointContent::capture(&notification.content),
            unknown: notification.unknown.clone(),
        }
    }

    pub(in crate::core::checkpoint::v1) fn restore(self) -> Result<Notification, String> {
        Ok(Notification {
            id: self.id,
            source: self.source.restore(),
            level: self.level.restore(),
            message: self.message,
            content: self.content.restore("pending notification content")?,
            unknown: self.unknown,
        })
    }
}
