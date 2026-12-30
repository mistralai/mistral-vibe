//! Private code-mode evaluator.
//!
//! The rest of Core depends on this evaluator-neutral interface. Deno and V8
//! types, isolate setup, source generation, watchdogs, and transpilation stay
//! inside `v8`. Durable replay records live with the program state machine.

use serde::Deserialize;
use serde::Serialize;
use serde_json::Value;

use crate::core::features::programmatic_tool_calling::RoundCut;
use crate::core::features::programmatic_tool_calling::RoundDeadline;
use crate::core::features::programmatic_tool_calling::TypeScriptTool;
use crate::core::features::programmatic_tool_calling::model::PartialEvaluation;
use crate::core::features::programmatic_tool_calling::model::ToolFunction;
use crate::core::features::programmatic_tool_calling::model::ToolState;
use crate::core::features::programmatic_tool_calling::model::ToolStateItem;
use crate::core::step_protocol::DeterminismContext;

mod v8;

pub(crate) use v8::Evaluator;
pub(crate) use v8::MAX_SOURCE_BYTES;
#[cfg(test)]
pub(crate) use v8::{
    isolate_permits_taken_on_this_thread, isolates_created_on_this_thread,
    wait_for_a_running_program,
};

pub(crate) struct EvaluationRequest<'a> {
    pub(crate) partial_evaluation: &'a PartialEvaluation,
    pub(crate) tools: &'a [TypeScriptTool],
    pub(crate) agent_types: &'a [String],
    pub(crate) execution_id: &'a str,
    /// Earlier evaluation rounds of this program. Each one sent at least one
    /// new external operation, so this is a lower bound on the effects the
    /// program has already sent.
    pub(crate) round: u32,
    pub(crate) determinism: DeterminismContext,
    pub(crate) max_program_effects: u32,
    pub(crate) max_program_operations: u32,
    /// Set once the program used its time budget. A program that then runs
    /// a fresh step instead of a tool call stops with this error.
    pub(crate) budget_error: Option<Value>,
    /// When the evaluator stops the program. All the evaluations of one
    /// `apply` share it: sibling programs, settled rounds, validation
    /// replays and the wait for an evaluator all count toward it.
    pub(crate) deadline: RoundDeadline,
    /// Core's decisions on the program's new tool calls, asked while the
    /// program runs. With it, a round whose calls Core settles itself goes
    /// on in the running program instead of ending; without it, every round
    /// ends at its first batch of new calls.
    pub(crate) settlement: Option<&'a mut dyn RoundSettlement>,
}

/// Core's side of a round that does not end for calls Core settles itself.
///
/// The evaluator records each round exactly as a replay of the program
/// would: it asks `settle_call` for each new call, and at the end of the
/// round's batch of calls it asks `next_round` for the records the next
/// round starts from. Core holds the records of the round the program runs,
/// so only the records a round changed cross between the two. When the
/// program could take a path a replay would not take, the evaluator calls
/// `abandon` and evaluates the round again without settlement, so the
/// records always match those of a replay.
pub(crate) trait RoundSettlement {
    /// The rejection Core records for a new call when it settles the call
    /// itself, without the Host: denied, or not fit for the time budget.
    /// `None` when the Host must take part.
    fn settle_call(&mut self, id: &str, function: &ToolFunction) -> Option<Value>;

    /// Ends the current round. Its records are the first `from` records of
    /// the round's start followed by `operations`, and its pending calls are
    /// the ones `settle_call` settled. The next round's start when Core
    /// settles all of them with those rejections and the program goes on;
    /// `None` when the round ends as it would without settlement.
    fn next_round(&mut self, from: usize, operations: Vec<ToolState>) -> Option<NextRound>;

    /// Gives up settling rounds in this evaluation. With `undo_last_round`,
    /// also takes back the round the last `next_round` started.
    fn abandon(&mut self, undo_last_round: bool);

    /// The round the program runs now: the request's, or the last one
    /// `next_round` started and `abandon` did not take back.
    fn current_round(&self) -> RoundStart;

    /// The deadline of the replay that evaluates the current round again
    /// after `abandon`: the one Core gives a round it starts now.
    fn replay_deadline(&self) -> RoundDeadline;
}

/// Where the next round starts, as a replay of the program would start it.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct NextRound {
    /// Index of the first record in `tool_state`. The records before it are
    /// those of the round that ended.
    pub(crate) from: usize,
    pub(crate) tool_state: Vec<ToolState>,
    pub(crate) execution_id: String,
    pub(crate) round: u32,
    pub(crate) budget_error: Option<Value>,
}

/// Where one round of the program starts: the records it replays and what
/// it names its new operations by.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct RoundStart {
    pub(crate) evaluation: PartialEvaluation,
    pub(crate) execution_id: String,
    pub(crate) round: u32,
    pub(crate) budget_error: Option<Value>,
}

impl RoundStart {
    /// The round `request` starts.
    pub(crate) fn of(request: &EvaluationRequest<'_>) -> Self {
        Self {
            evaluation: request.partial_evaluation.clone(),
            execution_id: request.execution_id.to_string(),
            round: request.round,
            budget_error: request.budget_error.clone(),
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum CodeResult {
    Success {
        value: Value,
    },
    Error {
        error: Value,
    },
    /// Core stopped the program at its round deadline. `error` is what the
    /// model sees, like any program error; `cut` is set only by Core, so a
    /// program cannot make its own error count as a cut round. Never read from
    /// the isolate's JSON.
    #[serde(skip_deserializing)]
    RoundCut {
        error: Value,
        cut: RoundCut,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum EvaluationOutcome {
    PartialEvaluation {
        partial_evaluation: PartialEvaluation,
        /// Output so far, for the summary of an interrupted program.
        #[serde(default, skip_serializing_if = "ProgramLogs::is_empty")]
        logs: ProgramLogs,
    },
    CodeResult {
        #[serde(skip_serializing_if = "Option::is_none")]
        stdout: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        stderr: Option<String>,
        tool_state: Vec<ToolStateItem>,
        /// For each `console.log` line, the number of `tool_state` entries
        /// recorded before it.
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        log_positions: Vec<usize>,
        result: CodeResult,
    },
    Error {
        error: Value,
    },
}

/// A suspended program's output so far.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq)]
pub(crate) struct ProgramLogs {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) stdout: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) stderr: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub(crate) log_positions: Vec<usize>,
}

impl ProgramLogs {
    fn is_empty(&self) -> bool {
        self.stdout.is_none() && self.stderr.is_none() && self.log_positions.is_empty()
    }
}

/// Evaluates one round on its own.
pub(crate) fn evaluate(request: EvaluationRequest<'_>) -> Result<EvaluationOutcome, String> {
    Evaluator::new().evaluate(request)
}
