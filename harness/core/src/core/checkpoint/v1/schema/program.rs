use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::core::features::programmatic_tool_calling::{ProgrammaticName, ToolFunction};
use crate::core::tools::external::{ExternalTool, RuntimeBuiltinToolName};
use crate::core::wire::message::UnknownFields;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq)]
pub(in crate::core::checkpoint::v1) enum CheckpointRuntimeBuiltinToolName {
    #[serde(rename = "self.wait")]
    SelfWait,
    #[serde(rename = "self.sleep")]
    SelfSleep,
    #[serde(rename = "file_system.read_file")]
    FileSystemReadFile,
    #[serde(rename = "file_system.write_file")]
    FileSystemWriteFile,
    #[serde(rename = "file_system.edit")]
    FileSystemEdit,
    /// Deprecated: Actions that older Sessions issued before the edit tool
    /// took the model's argument names. They restore as retired Actions.
    #[serde(rename = "file_system.search_replace")]
    DeprecatedFileSystemSearchReplace,
    #[serde(rename = "file_system.bash")]
    FileSystemBash,
    #[serde(rename = "skill.read")]
    SkillRead,
    #[serde(rename = "builtin.auth.request_sign_in")]
    SignInRequest,
    #[serde(rename = "builtin.auth.list_unauthenticated_sources")]
    SignInList,
    #[serde(rename = "process.start")]
    ProcessStart,
    #[serde(rename = "process.output")]
    ProcessOutput,
    #[serde(rename = "process.write")]
    ProcessWrite,
    #[serde(rename = "process.list")]
    ProcessList,
    #[serde(rename = "process.stop")]
    ProcessStop,
    #[serde(rename = "agents.list_configs")]
    SubagentListConfigs,
    #[serde(rename = "subagent.list")]
    SubagentList,
    #[serde(rename = "subagent.spawn")]
    SubagentSpawn,
    #[serde(rename = "subagent.wait")]
    SubagentWait,
    #[serde(rename = "subagent.send_message")]
    SubagentSendMessage,
    #[serde(rename = "subagent.interrupt")]
    SubagentInterrupt,
    #[serde(rename = "subagent.stop")]
    SubagentStop,
    #[serde(rename = "sessions.list")]
    SessionsList,
    #[serde(rename = "sessions.read")]
    SessionsRead,
}

impl CheckpointRuntimeBuiltinToolName {
    fn capture(name: &RuntimeBuiltinToolName) -> Self {
        match name {
            RuntimeBuiltinToolName::SelfWait => Self::SelfWait,
            RuntimeBuiltinToolName::SelfSleep => Self::SelfSleep,
            RuntimeBuiltinToolName::FileSystemReadFile => Self::FileSystemReadFile,
            RuntimeBuiltinToolName::FileSystemWriteFile => Self::FileSystemWriteFile,
            RuntimeBuiltinToolName::FileSystemEdit => Self::FileSystemEdit,
            RuntimeBuiltinToolName::DeprecatedFileSystemSearchReplace => {
                Self::DeprecatedFileSystemSearchReplace
            }
            RuntimeBuiltinToolName::FileSystemBash => Self::FileSystemBash,
            RuntimeBuiltinToolName::SkillRead => Self::SkillRead,
            RuntimeBuiltinToolName::SignInRequest => Self::SignInRequest,
            RuntimeBuiltinToolName::SignInList => Self::SignInList,
            RuntimeBuiltinToolName::ProcessStart => Self::ProcessStart,
            RuntimeBuiltinToolName::ProcessOutput => Self::ProcessOutput,
            RuntimeBuiltinToolName::ProcessWrite => Self::ProcessWrite,
            RuntimeBuiltinToolName::ProcessList => Self::ProcessList,
            RuntimeBuiltinToolName::ProcessStop => Self::ProcessStop,
            RuntimeBuiltinToolName::SubagentListConfigs => Self::SubagentListConfigs,
            RuntimeBuiltinToolName::SubagentList
            | RuntimeBuiltinToolName::DeprecatedSubagentList => Self::SubagentList,
            RuntimeBuiltinToolName::SubagentSpawn
            | RuntimeBuiltinToolName::DeprecatedSubagentSpawn => Self::SubagentSpawn,
            RuntimeBuiltinToolName::SubagentWait => Self::SubagentWait,
            RuntimeBuiltinToolName::SubagentSendMessage
            | RuntimeBuiltinToolName::DeprecatedSubagentSendMessage => Self::SubagentSendMessage,
            RuntimeBuiltinToolName::SubagentInterrupt
            | RuntimeBuiltinToolName::DeprecatedSubagentInterrupt => Self::SubagentInterrupt,
            RuntimeBuiltinToolName::SubagentStop => Self::SubagentStop,
            RuntimeBuiltinToolName::SessionsList => Self::SessionsList,
            RuntimeBuiltinToolName::SessionsRead => Self::SessionsRead,
        }
    }

    fn restore(self, invocation_name: &str) -> RuntimeBuiltinToolName {
        match self {
            Self::SelfWait => RuntimeBuiltinToolName::SelfWait,
            Self::SelfSleep => RuntimeBuiltinToolName::SelfSleep,
            Self::FileSystemReadFile => RuntimeBuiltinToolName::FileSystemReadFile,
            Self::FileSystemWriteFile => RuntimeBuiltinToolName::FileSystemWriteFile,
            Self::FileSystemEdit => RuntimeBuiltinToolName::FileSystemEdit,
            Self::DeprecatedFileSystemSearchReplace => {
                RuntimeBuiltinToolName::DeprecatedFileSystemSearchReplace
            }
            Self::FileSystemBash => RuntimeBuiltinToolName::FileSystemBash,
            Self::SkillRead => RuntimeBuiltinToolName::SkillRead,
            Self::SignInRequest => RuntimeBuiltinToolName::SignInRequest,
            Self::SignInList => RuntimeBuiltinToolName::SignInList,
            Self::ProcessStart => RuntimeBuiltinToolName::ProcessStart,
            Self::ProcessOutput => RuntimeBuiltinToolName::ProcessOutput,
            Self::ProcessWrite => RuntimeBuiltinToolName::ProcessWrite,
            Self::ProcessList => RuntimeBuiltinToolName::ProcessList,
            Self::ProcessStop => RuntimeBuiltinToolName::ProcessStop,
            Self::SubagentListConfigs => RuntimeBuiltinToolName::SubagentListConfigs,
            Self::SubagentList if invocation_name == "agent_list" => {
                RuntimeBuiltinToolName::DeprecatedSubagentList
            }
            Self::SubagentSpawn if invocation_name == "agent_spawn" => {
                RuntimeBuiltinToolName::DeprecatedSubagentSpawn
            }
            Self::SubagentList => RuntimeBuiltinToolName::SubagentList,
            Self::SubagentSpawn => RuntimeBuiltinToolName::SubagentSpawn,
            Self::SubagentWait => RuntimeBuiltinToolName::SubagentWait,
            Self::SubagentSendMessage if invocation_name == "agent_message" => {
                RuntimeBuiltinToolName::DeprecatedSubagentSendMessage
            }
            Self::SubagentInterrupt if invocation_name == "agent_interrupt" => {
                RuntimeBuiltinToolName::DeprecatedSubagentInterrupt
            }
            Self::SubagentSendMessage => RuntimeBuiltinToolName::SubagentSendMessage,
            Self::SubagentInterrupt => RuntimeBuiltinToolName::SubagentInterrupt,
            Self::SubagentStop => RuntimeBuiltinToolName::SubagentStop,
            Self::SessionsList => RuntimeBuiltinToolName::SessionsList,
            Self::SessionsRead => RuntimeBuiltinToolName::SessionsRead,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(in crate::core::checkpoint::v1) enum CheckpointExternalTool {
    RuntimeBuiltin {
        name: CheckpointRuntimeBuiltinToolName,
        arguments: Value,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
    Provided {
        group_name: String,
        tool_name: String,
        arguments: Value,
        #[serde(flatten)]
        unknown: UnknownFields,
    },
}

impl CheckpointExternalTool {
    pub(in crate::core::checkpoint::v1) fn capture(
        tool: &ExternalTool,
        kept: &UnknownFields,
    ) -> Self {
        match tool {
            ExternalTool::RuntimeBuiltin {
                name, arguments, ..
            } => Self::RuntimeBuiltin {
                name: CheckpointRuntimeBuiltinToolName::capture(name),
                arguments: arguments.clone(),
                unknown: kept.clone(),
            },
            ExternalTool::Provided {
                group_name,
                tool_name,
                arguments,
                ..
            } => Self::Provided {
                group_name: group_name.clone(),
                tool_name: tool_name.clone(),
                arguments: arguments.clone(),
                unknown: kept.clone(),
            },
        }
    }

    pub(in crate::core::checkpoint::v1) fn restore(
        self,
        invocation_name: String,
    ) -> (ExternalTool, UnknownFields) {
        match self {
            Self::RuntimeBuiltin {
                name,
                arguments,
                unknown,
            } => (
                ExternalTool::RuntimeBuiltin {
                    name: name.restore(&invocation_name),
                    invocation_name,
                    arguments,
                },
                unknown,
            ),
            Self::Provided {
                group_name,
                tool_name,
                arguments,
                unknown,
            } => (
                ExternalTool::Provided {
                    group_name,
                    tool_name,
                    invocation_name,
                    arguments,
                },
                unknown,
            ),
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(in crate::core::checkpoint::v1) struct CheckpointProgramFunction {
    name: String,
    arguments: Value,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointProgramFunction {
    pub(in crate::core::checkpoint::v1) fn capture(function: &ToolFunction) -> Self {
        Self {
            name: function.name.clone(),
            arguments: function.arguments.clone(),
            unknown: function.unknown.clone(),
        }
    }

    pub(in crate::core::checkpoint::v1) fn restore(self) -> ToolFunction {
        ToolFunction {
            name: self.name,
            arguments: self.arguments,
            unknown: self.unknown,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(in crate::core::checkpoint::v1) struct CheckpointProgrammaticName {
    namespace: String,
    name: String,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointProgrammaticName {
    pub(in crate::core::checkpoint::v1) fn capture(
        name: &ProgrammaticName,
        kept: &UnknownFields,
    ) -> Self {
        Self {
            namespace: name.namespace.clone(),
            name: name.name.clone(),
            unknown: kept.clone(),
        }
    }

    pub(in crate::core::checkpoint::v1) fn restore(self) -> (ProgrammaticName, UnknownFields) {
        (
            ProgrammaticName {
                namespace: self.namespace,
                name: self.name,
            },
            self.unknown,
        )
    }
}

#[cfg(test)]
mod tests {
    use super::CheckpointRuntimeBuiltinToolName;

    #[test]
    fn filesystem_tool_names_keep_the_exact_checkpoint_v1_encoding() {
        // Prepare
        let cases = [
            (
                CheckpointRuntimeBuiltinToolName::FileSystemReadFile,
                "file_system.read_file",
            ),
            (
                CheckpointRuntimeBuiltinToolName::FileSystemWriteFile,
                "file_system.write_file",
            ),
            (
                CheckpointRuntimeBuiltinToolName::FileSystemEdit,
                "file_system.edit",
            ),
            (
                CheckpointRuntimeBuiltinToolName::DeprecatedFileSystemSearchReplace,
                "file_system.search_replace",
            ),
            (
                CheckpointRuntimeBuiltinToolName::FileSystemBash,
                "file_system.bash",
            ),
        ];

        // Do
        let encoded = cases.map(|(name, _)| serde_json::to_value(name).unwrap());

        // Assert
        assert_eq!(
            encoded,
            cases.map(|(_, expected)| serde_json::Value::String(expected.to_string()))
        );
    }

    #[test]
    fn process_tool_names_keep_the_exact_checkpoint_v1_encoding() {
        // Prepare
        let cases = [
            (
                CheckpointRuntimeBuiltinToolName::ProcessStart,
                "process.start",
            ),
            (
                CheckpointRuntimeBuiltinToolName::ProcessOutput,
                "process.output",
            ),
            (
                CheckpointRuntimeBuiltinToolName::ProcessWrite,
                "process.write",
            ),
            (
                CheckpointRuntimeBuiltinToolName::ProcessList,
                "process.list",
            ),
            (
                CheckpointRuntimeBuiltinToolName::ProcessStop,
                "process.stop",
            ),
        ];

        // Do
        let encoded = cases.map(|(name, _)| serde_json::to_value(name).unwrap());

        // Assert
        assert_eq!(
            encoded,
            cases.map(|(_, expected)| serde_json::Value::String(expected.to_string()))
        );
    }

    #[test]
    fn skill_tool_name_keeps_the_exact_checkpoint_v1_encoding() {
        // Prepare
        let name = CheckpointRuntimeBuiltinToolName::SkillRead;

        // Do
        let encoded = serde_json::to_value(name).unwrap();

        // Assert
        assert_eq!(encoded, serde_json::Value::String("skill.read".to_string()));
    }

    #[test]
    fn subagent_tool_names_keep_the_exact_checkpoint_v1_encoding() {
        // Prepare
        let cases = [
            (
                CheckpointRuntimeBuiltinToolName::SubagentList,
                "subagent.list",
            ),
            (
                CheckpointRuntimeBuiltinToolName::SubagentSpawn,
                "subagent.spawn",
            ),
            (
                CheckpointRuntimeBuiltinToolName::SubagentWait,
                "subagent.wait",
            ),
            (
                CheckpointRuntimeBuiltinToolName::SubagentSendMessage,
                "subagent.send_message",
            ),
            (
                CheckpointRuntimeBuiltinToolName::SubagentInterrupt,
                "subagent.interrupt",
            ),
            (
                CheckpointRuntimeBuiltinToolName::SubagentStop,
                "subagent.stop",
            ),
        ];

        // Do
        let encoded = cases.map(|(name, _)| serde_json::to_value(name).unwrap());

        // Assert
        assert_eq!(
            encoded,
            cases.map(|(_, expected)| serde_json::Value::String(expected.to_string()))
        );
    }

    #[test]
    fn session_tool_names_keep_the_exact_checkpoint_v1_encoding() {
        // Prepare
        let cases = [
            (
                crate::core::tools::external::RuntimeBuiltinToolName::SessionsList,
                CheckpointRuntimeBuiltinToolName::SessionsList,
                "sessions.list",
                "sessions_list",
            ),
            (
                crate::core::tools::external::RuntimeBuiltinToolName::SessionsRead,
                CheckpointRuntimeBuiltinToolName::SessionsRead,
                "sessions.read",
                "sessions_read",
            ),
        ];

        // Do / Assert
        for (runtime_name, checkpoint_name, expected_wire, invocation_name) in cases {
            let captured = CheckpointRuntimeBuiltinToolName::capture(&runtime_name);
            assert_eq!(captured, checkpoint_name);
            assert_eq!(
                serde_json::to_value(captured).unwrap(),
                serde_json::Value::String(expected_wire.to_string())
            );
            let decoded: CheckpointRuntimeBuiltinToolName =
                serde_json::from_value(serde_json::Value::String(expected_wire.to_string()))
                    .unwrap();
            assert_eq!(decoded.restore(invocation_name), runtime_name);
        }
    }
}
