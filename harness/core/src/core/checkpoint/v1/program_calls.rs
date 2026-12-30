//! The checkpoint form of a turn's program calls: the failing calls that count toward the
//! repeated-failure limit. Every struct keeps the fields a newer build wrote and writes them back,
//! as ADR 0044 rule 7 asks of every checkpoint struct.

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::core::features::repeated_tool_failure::{FailingCalls, ProgramCalls, ProgramFailure};
use crate::core::wire::message::UnknownFields;

use super::schema::CheckpointContent;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(super) struct CheckpointProgramCalls {
    call_id: String,
    failing: CheckpointFailingCalls,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    stopped: bool,
    #[serde(flatten)]
    unknown: UnknownFields,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
struct CheckpointFailingCalls {
    failure: CheckpointProgramFailure,
    count: u32,
    every_call: bool,
    #[serde(flatten)]
    unknown: UnknownFields,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
struct CheckpointProgramFailure {
    tool: String,
    arguments: Value,
    error: Value,
    #[serde(default, skip_serializing_if = "CheckpointContent::is_empty")]
    content: CheckpointContent,
    #[serde(flatten)]
    unknown: UnknownFields,
}

impl CheckpointProgramCalls {
    pub(super) fn capture(calls: &ProgramCalls) -> Self {
        Self {
            call_id: calls.call_id.clone(),
            failing: CheckpointFailingCalls::capture(&calls.failing),
            stopped: calls.stopped,
            unknown: calls.unknown.clone(),
        }
    }

    pub(super) fn restore(self) -> ProgramCalls {
        ProgramCalls {
            call_id: self.call_id,
            failing: self.failing.restore(),
            stopped: self.stopped,
            unknown: self.unknown,
        }
    }
}

impl CheckpointFailingCalls {
    fn capture(failing: &FailingCalls) -> Self {
        Self {
            failure: CheckpointProgramFailure::capture(&failing.failure),
            count: failing.count,
            every_call: failing.every_call,
            unknown: failing.unknown.clone(),
        }
    }

    fn restore(self) -> FailingCalls {
        FailingCalls {
            failure: self.failure.restore(),
            count: self.count,
            every_call: self.every_call,
            unknown: self.unknown,
        }
    }
}

impl CheckpointProgramFailure {
    fn capture(failure: &ProgramFailure) -> Self {
        Self {
            tool: failure.tool.clone(),
            arguments: failure.arguments.clone(),
            error: failure.error.clone(),
            content: CheckpointContent::capture(&failure.content),
            unknown: failure.unknown.clone(),
        }
    }

    fn restore(self) -> ProgramFailure {
        ProgramFailure {
            tool: self.tool,
            arguments: self.arguments,
            error: self.error,
            content: self.content.into_blocks_unchecked(),
            unknown: self.unknown,
        }
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn program_calls_keep_unknown_fields_at_every_level_and_write_them_back() {
        let value = json!({
            "call_id": "program-1",
            "failing": {
                "failure": {
                    "tool": "file_system.read_file",
                    "arguments": { "path": "notes.txt" },
                    "error": { "code": "file_not_found" },
                    "content": [{ "type": "text", "text": "no such file", "future_block": true }],
                    "future_failure": true
                },
                "count": 2,
                "every_call": true,
                "future_failing": true
            },
            "stopped": true,
            "future_calls": true
        });

        let decoded: CheckpointProgramCalls = serde_json::from_value(value.clone()).unwrap();
        let restored = decoded.clone().restore();

        assert_eq!(CheckpointProgramCalls::capture(&restored), decoded);
        assert_eq!(serde_json::to_value(decoded).unwrap(), value);
    }
}
