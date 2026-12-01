//! Wire type for `PublicAgentResultEntry`: how one Turn of a subagent ended.

use serde::Deserialize;

/// `AgentResultOutcome`; an outcome from a newer server reads as `Unknown`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AgentResultOutcome {
    Completed,
    Failed,
    Cancelled,
    #[serde(other)]
    Unknown,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AgentResultEntry {
    pub agent_path: String,
    #[serde(default)]
    pub child_session_id: Option<String>,
    pub outcome: AgentResultOutcome,
    /// The error of a failed Turn, or the reason a cancelled one stopped.
    #[serde(default)]
    pub message: Option<String>,
    /// The subagent's last answer.
    #[serde(default)]
    pub output: Option<String>,
}

impl AgentResultEntry {
    /// The subagent's name: the last segment of its path.
    pub fn agent_name(&self) -> &str {
        self.agent_path
            .rsplit('/')
            .next()
            .unwrap_or(&self.agent_path)
    }

    /// Whether the Turn ended without the subagent's answer.
    pub fn ended_early(&self) -> bool {
        matches!(
            self.outcome,
            AgentResultOutcome::Failed | AgentResultOutcome::Cancelled
        )
    }
}
