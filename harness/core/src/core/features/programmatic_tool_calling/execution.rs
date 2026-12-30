use std::ops::ControlFlow;

use crate::core::error::CoreError;
use serde_json::Value;
use serde_json::json;

use crate::core::features::permissions::GrantKey;
use crate::core::features::programmatic_tool_calling::code_mode::{
    self, CodeResult, EvaluationOutcome, EvaluationRequest, ProgramLogs,
};
use crate::core::features::programmatic_tool_calling::model::PartialEvaluation;
use crate::core::features::programmatic_tool_calling::model::ToolKind;
use crate::core::features::programmatic_tool_calling::model::{
    ToolFunction, ToolState, ToolStateItem,
};
use crate::core::features::programmatic_tool_calling::round_deadline::{
    PROGRAM_ROUND_DEADLINE_EXCEEDED_CODE, PROGRAM_ROUND_NO_TIME_LEFT_CODE, RoundCut,
};
use crate::core::features::programmatic_tool_calling::state::{
    PendingProgramOperation, ProgramContinuation, ProgramExecution, UnfinishedOperation,
    resolve_tool_state, settled_rejection,
};
use crate::core::features::programmatic_tool_calling::time_budget::{
    BUDGET_EXCEEDED, ProgramClock, budget_exceeded_error,
};
use crate::core::features::programmatic_tool_calling::{
    CompletedProgramResult, ProgramContext, ProgramOutcome, ProgrammaticName, RoundDeadline,
    TypeScriptTool,
};
use crate::core::features::repeated_tool_failure::{
    self, ProgramCall, ProgramCalls, ProgramFailure,
};
use crate::core::helpers::json_len;
use crate::core::hooks::{
    HookResult, PreToolCallOutput, hook_failure_tool_result, skipped_tool_result,
};
use crate::core::step_protocol::DeterminismContext;
use crate::core::step_protocol::{Action, Observation};
use crate::core::tools::execution::external_call::{Admission, HookSide};
use crate::core::tools::external::{
    ExternalTool, ExternalToolCall, RuntimeBuiltinToolName, ToolOrigin, effect_id_for_operation,
};
use crate::core::tools::resolved::EffectiveCall;
use crate::core::tools::result::model_visible_content_block;
use crate::core::wire::content::text_content;
use crate::core::wire::content::{ContentBlock, is_source_image};
use crate::core::wire::message::UnknownFields;
use crate::core::wire::tool::{
    ProtocolError, StructuredContent, ToolCall, ToolResult, echoed_tool_name,
};

pub(super) fn start_program_execution(
    context: ProgramContext<'_>,
    call: &ToolCall,
    determinism: DeterminismContext,
    accepted_results: &mut Vec<AcceptedProgramResult>,
) -> Result<(ProgramOutcome, Vec<Action>), CoreError> {
    let code = call
        .arguments
        .get("code")
        .and_then(Value::as_str)
        .ok_or_else(|| CoreError::invalid_command("run_typescript code must be a string"))?;
    drive_program_execution(
        context,
        call,
        ProgramContinuation {
            partial_evaluation: PartialEvaluation {
                code: code.to_string(),
                input: json!({}),
                tool_state: Vec::new(),
            },
            round: 0,
            clock: ProgramClock::started_at(determinism.time_unix_ms),
        },
        determinism,
        accepted_results,
    )
}

struct ClassifiedProgramInput {
    accepted_result: Option<AcceptedProgramResult>,
    transition: ProgramInputTransition,
    warning: Option<Observation>,
}

impl ClassifiedProgramInput {
    fn resume_after_hook(
        action_id: String,
        call: &ExternalToolCall,
        result: ToolResult,
        duration_ms: Option<u64>,
    ) -> Self {
        Self {
            accepted_result: Some(accepted_program_result(
                call.clone(),
                result.clone(),
                duration_ms,
            )),
            transition: ProgramInputTransition::Resume { action_id, result },
            warning: None,
        }
    }
}

enum ProgramInputTransition {
    /// Settles the operation that waits for `action_id` and resumes the program.
    Resume {
        action_id: String,
        result: ToolResult,
    },
    AwaitPostHook {
        action_id: String,
        hook_binding_ids: Vec<String>,
        result: ToolResult,
        duration_ms: Option<u64>,
    },
    AwaitApprovalAfterPreHook {
        action_id: String,
        effective_call: ExternalToolCall,
        grant_key: GrantKey,
        programmatic_name: ProgrammaticName,
    },
    ContinueAfterPreHook {
        action_id: String,
        /// The call after pre-tool hooks.
        effective_call: ExternalToolCall,
        /// `effective_call` fit to the time budget: the call Core sends.
        sent_call: ExternalToolCall,
    },
}

pub(crate) enum ProgramInput {
    ToolResult {
        action_id: String,
        result: ToolResult,
        /// How long the tool ran, when the Runtime measured it.
        reported_duration_ms: Option<u64>,
    },
    ApprovalResult {
        action_id: String,
        result: ToolResult,
    },
    HookCompleted {
        action_id: String,
        result: HookResult,
    },
    HookFailed {
        action_id: String,
        error: ProtocolError,
    },
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct AcceptedProgramResult {
    pub(crate) action_id: String,
    pub(crate) operation_id: String,
    pub(crate) call: ExternalTool,
    pub(crate) result: ToolResult,
    pub(crate) duration_ms: Option<u64>,
}

pub(crate) enum ProgramAdvance {
    Pending {
        actions: Vec<Action>,
    },
    Completed {
        completed: Box<CompletedProgramResult>,
    },
}

pub(crate) struct ProgramTransition {
    pub(crate) advance: ProgramAdvance,
    pub(crate) accepted_results: Vec<AcceptedProgramResult>,
    /// A warning about the input, reported before its accepted results.
    pub(crate) warning: Option<Observation>,
}

fn drive_program_execution(
    context: ProgramContext<'_>,
    call: &ToolCall,
    mut continuation: ProgramContinuation,
    determinism: DeterminismContext,
    accepted_results: &mut Vec<AcceptedProgramResult>,
) -> Result<(ProgramOutcome, Vec<Action>), CoreError> {
    // One Step can settle many permission-denied rounds. Most of them go on
    // in the running program (`RoundSettlement`); the others replay it.
    // Keep replay iterative so each round does not grow the call stack.
    // Under a Host round limit they share one deadline, so they wait for an
    // isolate once.
    let mut evaluator = code_mode::Evaluator::new();
    let mut settles_in_place = settles_rounds_in_place();
    loop {
        match evaluate_program_round(
            &mut evaluator,
            &mut settles_in_place,
            context,
            call,
            continuation,
            determinism,
            accepted_results,
        )? {
            ControlFlow::Break(outcome) => return Ok(outcome),
            ControlFlow::Continue(next) => continuation = next,
        }
    }
}

#[cfg(test)]
thread_local! {
    /// Whether rounds Core settles itself go on in the running program.
    /// Tests turn it off to compare with the program's replay.
    static SETTLES_ROUNDS_IN_PLACE: std::cell::Cell<bool> = const { std::cell::Cell::new(true) };
}

#[cfg(test)]
fn settles_rounds_in_place() -> bool {
    SETTLES_ROUNDS_IN_PLACE.with(std::cell::Cell::get)
}

#[cfg(not(test))]
fn settles_rounds_in_place() -> bool {
    true
}

/// Makes this thread settle every round by replaying the program, until the
/// returned guard is dropped.
#[cfg(test)]
pub(crate) fn settle_rounds_by_replay() -> impl Drop {
    struct Restore(bool);
    impl Drop for Restore {
        fn drop(&mut self) {
            SETTLES_ROUNDS_IN_PLACE.with(|enabled| enabled.set(self.0));
        }
    }
    Restore(SETTLES_ROUNDS_IN_PLACE.with(|enabled| enabled.replace(false)))
}

/// One evaluation round of a program, with what Core decided when it
/// started.
#[derive(Clone, Debug)]
struct Round {
    /// The records the round replays.
    partial_evaluation: PartialEvaluation,
    round: u32,
    clock: ProgramClock,
    execution_id: String,
    /// Set when the program used its time budget before this round: it
    /// stops before its next tool call.
    budget_error: Option<Value>,
}

impl Round {
    fn start(
        context: ProgramContext<'_>,
        call: &ToolCall,
        continuation: ProgramContinuation,
        now_unix_ms: u64,
    ) -> Self {
        let ProgramContinuation {
            partial_evaluation,
            round,
            mut clock,
        } = continuation;
        let budget_ms = context.settings().max_elapsed_ms;
        clock.start_round(now_unix_ms);
        let used_ms = clock.used_at(now_unix_ms);
        Self {
            partial_evaluation,
            round,
            clock,
            execution_id: typescript_execution_id(context.message_count(), &call.id, round),
            budget_error: (used_ms >= budget_ms).then(|| budget_exceeded_error(budget_ms, used_ms)),
        }
    }
}

fn evaluate_program_round(
    evaluator: &mut code_mode::Evaluator,
    settles_in_place: &mut bool,
    context: ProgramContext<'_>,
    call: &ToolCall,
    continuation: ProgramContinuation,
    determinism: DeterminismContext,
    accepted_results: &mut Vec<AcceptedProgramResult>,
) -> Result<ControlFlow<(ProgramOutcome, Vec<Action>), ProgramContinuation>, CoreError> {
    let round = Round::start(context, call, continuation, determinism.time_unix_ms);
    let mut in_place = settles_in_place.then(|| InPlaceRounds {
        context,
        call,
        now_unix_ms: determinism.time_unix_ms,
        current: round.clone(),
        undo: None,
        accepted_results: Vec::new(),
        settling: Vec::new(),
        abandoned: false,
    });
    let outcome = evaluator
        .evaluate(evaluation_request(
            context,
            &round.partial_evaluation,
            &round.execution_id,
            round.round,
            determinism,
            round.budget_error.clone(),
            in_place
                .as_mut()
                .map(|in_place| in_place as &mut dyn code_mode::RoundSettlement),
        ))
        .map_err(CoreError::invariant)?;
    let round = match in_place {
        None => round,
        Some(in_place) => {
            *settles_in_place = !in_place.abandoned;
            accepted_results.extend(in_place.accepted_results);
            in_place.current
        }
    };
    end_round(
        context,
        call,
        &round,
        outcome,
        determinism.time_unix_ms,
        accepted_results,
    )
}

/// Rounds Core settles in the running program: the decisions the evaluator
/// asks for, made by the same rules as a round that ends (`end_round`).
struct InPlaceRounds<'c> {
    context: ProgramContext<'c>,
    call: &'c ToolCall,
    now_unix_ms: u64,
    /// The round the program runs.
    current: Round,
    /// The round before `current`, and how many of `accepted_results` came
    /// before it ended, to take `current` back.
    undo: Option<(Round, usize)>,
    /// What the rounds settled in the program accepted, in order.
    accepted_results: Vec<AcceptedProgramResult>,
    /// The calls of the current round that `settle_call` settled, with their
    /// rejections.
    settling: Vec<(String, Value)>,
    abandoned: bool,
}

impl code_mode::RoundSettlement for InPlaceRounds<'_> {
    fn settle_call(&mut self, id: &str, function: &ToolFunction) -> Option<Value> {
        if self.abandoned || self.current.budget_error.is_some() {
            return None;
        }
        let admitted = admit_operation(
            self.context,
            self.current.clock,
            self.context.settings().max_elapsed_ms,
            self.now_unix_ms,
            id,
            function,
        )
        .ok()?;
        let AdmittedOperation::Settled(settled) = admitted else {
            return None;
        };
        let rejection = settled_rejection(settled.result)?;
        self.settling.push((id.to_string(), rejection.clone()));
        Some(rejection)
    }

    fn next_round(
        &mut self,
        from: usize,
        operations: Vec<ToolState>,
    ) -> Option<code_mode::NextRound> {
        let settling = std::mem::take(&mut self.settling);
        let start = &self.current.partial_evaluation;
        if self.abandoned || from > start.tool_state.len() {
            return None;
        }
        // The records before `from` keep the fields a newer build saved on
        // them, as a replay keeps them; the round's new operations have none.
        let mut tool_state = start.tool_state[..from].to_vec();
        tool_state.extend(operations.into_iter().map(ToolStateItem::from));
        let evaluated = PartialEvaluation {
            code: start.code.clone(),
            input: start.input.clone(),
            tool_state,
        };
        let pending = pending_operation_ids(&evaluated);
        let mut accepted_results = Vec::new();
        let Ok(ControlFlow::Continue(next)) = end_round(
            self.context,
            self.call,
            &self.current,
            EvaluationOutcome::PartialEvaluation {
                partial_evaluation: evaluated,
                logs: ProgramLogs::default(),
            },
            self.now_unix_ms,
            &mut accepted_results,
        ) else {
            return None;
        };
        let promised = settled_as_promised(&pending, &next.partial_evaluation, &settling);
        debug_assert!(
            promised,
            "Core settled a round other than its calls were settled while the program ran"
        );
        if !promised {
            return None;
        }
        let ended = std::mem::replace(
            &mut self.current,
            Round::start(self.context, self.call, next, self.now_unix_ms),
        );
        self.undo = Some((ended, self.accepted_results.len()));
        self.accepted_results.extend(accepted_results);
        Some(code_mode::NextRound {
            from,
            tool_state: self.current.partial_evaluation.tool_state[from..]
                .iter()
                .map(|item| item.state.clone())
                .collect(),
            execution_id: self.current.execution_id.clone(),
            round: self.current.round,
            budget_error: self.current.budget_error.clone(),
        })
    }

    fn abandon(&mut self, undo_last_round: bool) {
        self.settling.clear();
        self.abandoned = true;
        if undo_last_round && let Some((ended, accepted)) = self.undo.take() {
            self.current = ended;
            self.accepted_results.truncate(accepted);
        }
    }

    fn current_round(&self) -> code_mode::RoundStart {
        code_mode::RoundStart {
            evaluation: self.current.partial_evaluation.clone(),
            execution_id: self.current.execution_id.clone(),
            round: self.current.round,
            budget_error: self.current.budget_error.clone(),
        }
    }

    fn replay_deadline(&self) -> RoundDeadline {
        round_deadline(self.context)
    }
}

fn pending_operation_ids(evaluation: &PartialEvaluation) -> Vec<String> {
    evaluation
        .tool_state
        .iter()
        .filter_map(|operation| match &operation.state {
            ToolState::Pending { id, .. } => Some(id.clone()),
            _ => None,
        })
        .collect()
}

/// Whether the round whose pending calls were `pending` settled exactly the
/// calls the program already saw rejected, with the same rejections.
fn settled_as_promised(
    pending: &[String],
    next: &PartialEvaluation,
    settling: &[(String, Value)],
) -> bool {
    pending.len() == settling.len()
        && settling.iter().all(|(id, rejection)| {
            pending.contains(id)
                && next.tool_state.iter().any(|operation| {
                    matches!(&operation.state, ToolState::Rejected { id: settled, error, .. } if settled == id && error == rejection)
                })
        })
}

/// What Core does with the outcome of one round: the program's result, the
/// calls it sends the Host, or the next round when Core settled every call
/// itself.
fn end_round(
    context: ProgramContext<'_>,
    call: &ToolCall,
    round: &Round,
    outcome: EvaluationOutcome,
    now_unix_ms: u64,
    accepted_results: &mut Vec<AcceptedProgramResult>,
) -> Result<ControlFlow<(ProgramOutcome, Vec<Action>), ProgramContinuation>, CoreError> {
    let Round {
        partial_evaluation,
        round,
        clock,
        execution_id: _,
        budget_error,
    } = round;
    let (round, clock) = (*round, *clock);
    let budget_ms = context.settings().max_elapsed_ms;
    match outcome {
        EvaluationOutcome::PartialEvaluation {
            partial_evaluation: evaluated,
            logs,
        } => {
            if let Some(error) = budget_error.clone() {
                // The program reached its next tool calls after the budget
                // ran out: it stops before them, so steering gets in.
                accepted_results.extend(unstarted_program_results(
                    context,
                    &partial_evaluation.tool_state,
                    &evaluated.tool_state,
                    Some(&error),
                ));
                let result = failed_program_tool_result(
                    context.descriptors(),
                    &logs,
                    &evaluated.tool_state,
                    error,
                    None,
                )?;
                return Ok(ControlFlow::Break((
                    completed_program(context, result, &call.id, &evaluated.tool_state),
                    Vec::new(),
                )));
            }
            let calls = program_calls(context, &call.id, &evaluated.tool_state);
            if context.repeated_failure_limit_reached(calls.as_ref()) {
                let error = repeated_failure_error();
                accepted_results.extend(unstarted_program_results(
                    context,
                    &partial_evaluation.tool_state,
                    &evaluated.tool_state,
                    Some(&error),
                ));
                let result = failed_program_tool_result(
                    context.descriptors(),
                    &logs,
                    &evaluated.tool_state,
                    error,
                    None,
                )?;
                let calls = calls.map(|calls| ProgramCalls {
                    stopped: true,
                    ..calls
                });
                return Ok(ControlFlow::Break((
                    ProgramOutcome::Completed(Box::new(CompletedProgramResult { result, calls })),
                    Vec::new(),
                )));
            }
            accepted_results.extend(unstarted_program_results(
                context,
                &partial_evaluation.tool_state,
                &evaluated.tool_state,
                None,
            ));
            let mut partial_evaluation = evaluated;
            let (pending_operations, unstarted) = admit_pending_operations(
                context,
                &partial_evaluation,
                clock,
                budget_ms,
                now_unix_ms,
            )?;
            if pending_operations.is_empty() && unstarted.is_empty() {
                return Err(CoreError::invalid_command(
                    "TypeScript partial evaluation contains no pending effects",
                ));
            }

            for settled in &unstarted {
                resolve_tool_state(
                    &mut partial_evaluation,
                    &settled.operation_id,
                    settled.result.clone(),
                )?;
            }
            accepted_results.extend(unstarted);
            if pending_operations.is_empty() {
                let continuation =
                    ProgramContinuation::after_round(partial_evaluation, round, clock)?;
                return Ok(ControlFlow::Continue(continuation));
            }

            let execution = ProgramExecution::new(
                partial_evaluation,
                pending_operations,
                round,
                clock,
                now_unix_ms,
            );
            let pending_actions = execution.pending_actions(context.turn_id());
            Ok(ControlFlow::Break((
                ProgramOutcome::Pending(Box::new(execution)),
                pending_actions,
            )))
        }
        EvaluationOutcome::CodeResult {
            stdout,
            stderr,
            tool_state,
            log_positions,
            result,
        } => {
            let stop_error = match &result {
                CodeResult::Error { error } | CodeResult::RoundCut { error, .. } => Some(error),
                CodeResult::Success { .. } => None,
            };
            accepted_results.extend(unstarted_program_results(
                context,
                &partial_evaluation.tool_state,
                &tool_state,
                stop_error,
            ));
            let result = completed_program_tool_result(
                context.descriptors(),
                &ProgramLogs {
                    stdout,
                    stderr,
                    log_positions,
                },
                &tool_state,
                result,
            )?;
            Ok(ControlFlow::Break((
                completed_program(context, result, &call.id, &tool_state),
                Vec::new(),
            )))
        }
        EvaluationOutcome::Error { error } => {
            let result = failed_program_tool_result(
                context.descriptors(),
                &ProgramLogs::default(),
                &partial_evaluation.tool_state,
                error,
                None,
            )?;
            Ok(ControlFlow::Break((
                completed_program(context, result, &call.id, &partial_evaluation.tool_state),
                Vec::new(),
            )))
        }
    }
}

fn completed_program(
    context: ProgramContext<'_>,
    result: ToolResult,
    call_id: &str,
    tool_state: &[ToolStateItem],
) -> ProgramOutcome {
    ProgramOutcome::Completed(Box::new(CompletedProgramResult {
        result,
        calls: program_calls(context, call_id, tool_state),
    }))
}

pub(crate) fn running_program_calls(
    context: ProgramContext<'_>,
    call_id: &str,
    execution: &ProgramExecution,
) -> Option<ProgramCalls> {
    program_calls(context, call_id, execution.tool_state())
}

fn program_calls(
    context: ProgramContext<'_>,
    call_id: &str,
    tool_state: &[ToolStateItem],
) -> Option<ProgramCalls> {
    if !context.counts_repeated_failures() {
        return None;
    }
    ProgramCalls::new(
        call_id,
        tool_state
            .iter()
            .filter_map(|operation| match &operation.state {
                // A retry loop's backoff neither counts nor ends the run of failures.
                ToolState::Resolved { function, .. } | ToolState::Rejected { function, .. }
                    if is_sleep(context, function) =>
                {
                    None
                }
                ToolState::Resolved {
                    kind: ToolKind::External,
                    ..
                } => Some(ProgramCall::Succeeded),
                ToolState::Rejected {
                    kind: ToolKind::External,
                    function,
                    error,
                    content,
                    ..
                } => Some(ProgramCall::Failed(Box::new(ProgramFailure {
                    tool: function.name.clone(),
                    arguments: function.arguments.clone(),
                    error: error.clone(),
                    content: content.clone(),
                    unknown: UnknownFields::new(),
                }))),
                _ => None,
            }),
    )
}

fn is_sleep(context: ProgramContext<'_>, function: &ToolFunction) -> bool {
    context
        .resolve_operation(&function.name, function.arguments.clone())
        .is_some_and(|resolved| {
            matches!(
                resolved.tool,
                ExternalTool::RuntimeBuiltin {
                    name: RuntimeBuiltinToolName::SelfSleep,
                    ..
                }
            )
        })
}

fn repeated_failure_error() -> Value {
    json!({
        "name": repeated_tool_failure::PROGRAM_STOPPED,
        "message": "run_typescript stopped before its next tool call because the same tool call failed repeatedly.",
    })
}

/// Admits each operation of a partial evaluation that reached its tool calls:
/// resolved into a pending operation, or settled without starting, when a
/// pre-tool hook must run first, the operation asks for approval, the budget
/// cannot fit it, or admission denies it.
fn admit_pending_operations(
    context: ProgramContext<'_>,
    partial_evaluation: &PartialEvaluation,
    clock: ProgramClock,
    budget_ms: u64,
    now_unix_ms: u64,
) -> Result<(Vec<PendingProgramOperation>, Vec<AcceptedProgramResult>), CoreError> {
    let mut pending_operations = Vec::new();
    let mut unstarted = Vec::new();
    for (operation_id, function) in partial_evaluation
        .tool_state
        .iter()
        .filter_map(|operation| match &operation.state {
            ToolState::Pending { id, function, .. } => Some((id, function)),
            _ => None,
        })
    {
        match admit_operation(
            context,
            clock,
            budget_ms,
            now_unix_ms,
            operation_id,
            function,
        )? {
            AdmittedOperation::Pending(operation) => pending_operations.push(operation),
            AdmittedOperation::Settled(result) => unstarted.push(result),
        }
    }
    Ok((pending_operations, unstarted))
}

enum AdmittedOperation {
    /// The operation waits for the Host: a pre-tool hook, an approval, or
    /// the tool itself.
    Pending(PendingProgramOperation),
    /// Core settled the operation without starting it: denied, or not fit
    /// for the time budget.
    Settled(AcceptedProgramResult),
}

fn admit_operation(
    context: ProgramContext<'_>,
    clock: ProgramClock,
    budget_ms: u64,
    now_unix_ms: u64,
    operation_id: &str,
    function: &ToolFunction,
) -> Result<AdmittedOperation, CoreError> {
    let resolved = context
        .resolve_operation(&function.name, function.arguments.clone())
        .ok_or_else(|| {
            CoreError::invalid_command(format!(
                "unknown programmatic tool {:?}",
                echoed_tool_name(&function.name)
            ))
        })?;
    let operation_call = ExternalToolCall {
        action_id: effect_id_for_operation(ToolOrigin::Programmatic, operation_id),
        call_id: operation_id.to_string(),
        origin: ToolOrigin::Programmatic,
        call: resolved.tool,
    };
    let hook_binding_ids = resolved.pre_hook_binding_ids;
    if !hook_binding_ids.is_empty() {
        return Ok(AdmittedOperation::Pending(
            PendingProgramOperation::awaiting_pre_hook(operation_call, hook_binding_ids),
        ));
    }
    Ok(match context.admit(&operation_call) {
        Admission::Run => match clock.fit(&operation_call, budget_ms, now_unix_ms) {
            Ok(call) => AdmittedOperation::Pending(PendingProgramOperation::pending(
                &operation_call,
                call,
                now_unix_ms,
            )),
            Err(result) => {
                AdmittedOperation::Settled(accepted_program_result(operation_call, *result, None))
            }
        },
        Admission::Deny(result) => {
            AdmittedOperation::Settled(accepted_program_result(operation_call, result, None))
        }
        Admission::Ask(grant_key) => {
            let programmatic_name = context.resolve_programmatic_name(&operation_call)?;
            AdmittedOperation::Pending(PendingProgramOperation::awaiting_approval(
                operation_call,
                grant_key,
                programmatic_name,
            ))
        }
    })
}

/// Committed results for the calls of one round that never started, so that
/// each one is recorded like a call Core denied: calls whose arguments the
/// sandbox rejected, and, when the program stopped with `stop_error`, calls
/// still pending.
fn unstarted_program_results(
    context: ProgramContext<'_>,
    before: &[ToolStateItem],
    after: &[ToolStateItem],
    stop_error: Option<&Value>,
) -> Vec<AcceptedProgramResult> {
    let settled_before = |operation_id: &str| {
        before.iter().any(|operation| match &operation.state {
            ToolState::Resolved { id, .. } | ToolState::Rejected { id, .. } => id == operation_id,
            ToolState::Pending { .. } => false,
        })
    };
    after
        .iter()
        .filter_map(|operation| match &operation.state {
            ToolState::Rejected {
                kind: ToolKind::External,
                id,
                function,
                error,
                ..
            } if !settled_before(id) => Some((id, function, error)),
            ToolState::Pending {
                kind: ToolKind::External,
                id,
                function,
            } => stop_error.map(|error| (id, function, error)),
            _ => None,
        })
        .filter_map(|(operation_id, function, error)| {
            // A Runtime reads a call's arguments as an object; the error names the rejected value.
            let arguments = if function.arguments.is_object() {
                function.arguments.clone()
            } else {
                json!({})
            };
            let resolved = context.resolve_operation(&function.name, arguments)?;
            let call = ExternalToolCall {
                action_id: effect_id_for_operation(ToolOrigin::Programmatic, operation_id),
                call_id: operation_id.clone(),
                origin: ToolOrigin::Programmatic,
                call: resolved.tool,
            };
            Some(accepted_program_result(
                call,
                unstarted_tool_result(error),
                None,
            ))
        })
        .collect()
}

fn unstarted_tool_result(error: &Value) -> ToolResult {
    let message = error
        .get("message")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();
    hook_failure_tool_result(ProtocolError {
        code: program_error_code(error),
        message,
        retryable: false,
        details: error.get("details").cloned().unwrap_or(Value::Null),
    })
}

/// The protocol code of a program error: a `ToolError` keeps the failed tool's code; other
/// errors are named by their class. The codes of a round cut are Core's own: a program that
/// throws one gets `ExecutionError`, so only Core's cuts carry them.
fn program_error_code(error: &Value) -> String {
    let name = error.get("name").and_then(Value::as_str);
    let code = (name == Some("ToolError"))
        .then(|| error.get("code").and_then(Value::as_str))
        .flatten()
        .or(name)
        .unwrap_or("ExecutionError");
    if [
        PROGRAM_ROUND_DEADLINE_EXCEEDED_CODE,
        PROGRAM_ROUND_NO_TIME_LEFT_CODE,
    ]
    .contains(&code)
    {
        return "ExecutionError".to_string();
    }
    code.to_string()
}

fn completed_program_tool_result(
    descriptors: &[TypeScriptTool],
    logs: &ProgramLogs,
    tool_state: &[ToolStateItem],
    result: CodeResult,
) -> Result<ToolResult, CoreError> {
    match result {
        CodeResult::Success { value } => {
            if let Some(blocks) = returned_content_blocks(&value) {
                let mut content = program_logs(logs);
                content.extend(blocks);
                return Ok(ToolResult::Success {
                    content,
                    structured_content: StructuredContent::Absent,
                    meta: None,
                });
            }
            let mut content = text_content(
                serde_json::to_string(&value)
                    .map_err(|error| CoreError::invariant(error.to_string()))?,
            );
            content.extend(program_logs(logs));
            content.extend(retained_program_content(descriptors, tool_state));
            Ok(ToolResult::Success {
                content,
                structured_content: StructuredContent::present(value),
                meta: None,
            })
        }
        CodeResult::Error { error } => {
            failed_program_tool_result(descriptors, logs, tool_state, error, None)
        }
        CodeResult::RoundCut { error, cut } => {
            failed_program_tool_result(descriptors, logs, tool_state, error, Some(cut))
        }
    }
}

/// The failed `run_typescript` result of a program error. Only a `cut` gives the result a
/// round-cut code: a program error is coded by `program_error_code`.
fn failed_program_tool_result(
    descriptors: &[TypeScriptTool],
    logs: &ProgramLogs,
    tool_state: &[ToolStateItem],
    error: Value,
    cut: Option<RoundCut>,
) -> Result<ToolResult, CoreError> {
    let code = cut.map_or_else(|| program_error_code(&error), |cut| cut.code().to_string());
    let message = error
        .get("message")
        .and_then(Value::as_str)
        .map(str::to_string)
        .unwrap_or_else(|| error.to_string());
    let mut content = text_content(format!(
        "run_typescript failed: {}",
        serde_json::to_string(&error).map_err(|error| CoreError::invariant(error.to_string()))?
    ));
    if let Some(summary) = program_call_summary(
        tool_state,
        &logs.log_positions,
        |runtime_name| program_display_name(descriptors, runtime_name),
        |_| CallStatus::NotStarted,
    ) {
        content.extend(text_content(summary));
    }
    content.extend(program_logs(logs));
    content.extend(retained_program_content(descriptors, tool_state));
    Ok(ToolResult::Failure {
        content,
        structured_content: StructuredContent::Absent,
        meta: None,
        error: ProtocolError {
            code,
            message,
            retryable: false,
            details: error.get("details").cloned().unwrap_or(Value::Null),
        },
    })
}

/// The content blocks a program returned, if its value is an array of them. An
/// array that holds a source image is ordinary JSON: a program cannot hand the
/// model a pointer to bytes the Runtime holds. A source image a tool returned
/// to the program still reaches the model with the program's retained tool
/// content.
fn returned_content_blocks(value: &Value) -> Option<Vec<ContentBlock>> {
    if value.as_array().is_none_or(Vec::is_empty) {
        return None;
    }
    let blocks = serde_json::from_value::<Vec<ContentBlock>>(value.clone()).ok()?;
    (!blocks.iter().any(is_source_image)).then_some(blocks)
}

fn program_logs(logs: &ProgramLogs) -> Vec<ContentBlock> {
    let mut content = Vec::new();
    if let Some(stdout) = logs.stdout.as_deref().filter(|value| !value.is_empty()) {
        content.extend(text_content(format!("stdout:\n{stdout}")));
    }
    if let Some(stderr) = logs.stderr.as_deref().filter(|value| !value.is_empty()) {
        content.extend(text_content(format!("stderr:\n{stderr}")));
    }
    content
}

fn retained_program_content(
    descriptors: &[TypeScriptTool],
    tool_state: &[ToolStateItem],
) -> Vec<ContentBlock> {
    retained_program_content_with_name(tool_state, |runtime_name| {
        program_display_name(descriptors, runtime_name)
    })
}

fn program_display_name(descriptors: &[TypeScriptTool], runtime_name: &str) -> String {
    descriptors
        .iter()
        .find(|descriptor| descriptor.name == runtime_name)
        .map(|descriptor| descriptor.programmatic_name.display_name())
        .unwrap_or_else(|| format!("tools.{runtime_name}"))
}

/// Largest stopped-program summary, in bytes. The summary names operations and
/// never copies their results, so a program that made many large tool calls
/// still returns a small failure.
const MAX_SUMMARY_BYTES: usize = 4 * 1024;
/// Most entries a summary lists. A longer list keeps its first and last
/// entries and replaces the middle with one line.
const MAX_SUMMARY_ENTRIES: usize = 24;
const SUMMARY_HEAD_ENTRIES: usize = 8;
const MAX_SUMMARY_NAME_CHARS: usize = 80;
const CONSOLE_LOG: &str = "console.log";

/// Error codes of operations that never started. Core and the Runtime check
/// arguments before any effect. A sleep the time budget refused or cut short
/// has no effects, so it counts as not started too.
const UNSTARTED_ERROR_CODES: [&str; 6] = [
    "invalid_arguments",
    "permission_denied",
    "approval_failed",
    "tool_skipped",
    BUDGET_EXCEEDED,
    repeated_tool_failure::PROGRAM_STOPPED,
];

#[derive(Clone, Copy, PartialEq)]
enum CallStatus {
    Done,
    Failed,
    Running,
    NotStarted,
}

impl CallStatus {
    fn label(self) -> &'static str {
        match self {
            Self::Done => "done",
            Self::Failed => "failed, check effects",
            Self::Running => "still running, check effects",
            Self::NotStarted => "never started",
        }
    }

    fn short_label(self) -> &'static str {
        match self {
            Self::Failed => "failed",
            Self::Running => "still running",
            status => status.label(),
        }
    }
}

/// Consecutive calls with the same name and status. `console.log` entries
/// have no status and count log lines instead of tool calls.
struct SummaryEntry {
    name: String,
    status: Option<CallStatus>,
    first: usize,
    last: usize,
}

impl SummaryEntry {
    fn line(&self) -> String {
        let name = truncate_chars(&self.name, MAX_SUMMARY_NAME_CHARS);
        let range = index_range(self.first, self.last);
        match self.status {
            Some(status) => format!("{name} {range}: {}", status.label()),
            None => format!("{name} {range}"),
        }
    }
}

fn index_range(first: usize, last: usize) -> String {
    if first == last {
        first.to_string()
    } else {
        format!("{first}-{last}")
    }
}

/// The content an interrupted program adds after its Interrupted error: the
/// list of its calls and what it printed before it stopped.
pub(crate) fn interrupted_program_content(
    context: ProgramContext<'_>,
    execution: &ProgramExecution,
    call_id: &str,
    determinism: DeterminismContext,
) -> Vec<ContentBlock> {
    let logs = printed_output(context, execution, call_id, determinism);
    let descriptors = context.descriptors();
    let mut content = Vec::new();
    if let Some(summary) = program_call_summary(
        execution.tool_state(),
        &logs.log_positions,
        |runtime_name| program_display_name(descriptors, runtime_name),
        |operation_id| match execution.unfinished_operation(operation_id) {
            UnfinishedOperation::NotStarted => CallStatus::NotStarted,
            UnfinishedOperation::Running => CallStatus::Running,
            UnfinishedOperation::Finished { failed: false } => CallStatus::Done,
            UnfinishedOperation::Finished { failed: true } => CallStatus::Failed,
        },
    ) {
        content.extend(text_content(summary));
    }
    content.extend(program_logs(&logs));
    content
}

/// What a suspended program printed so far. Core does not keep it, so it
/// replays the recorded operations, which reproduces the same output. A
/// replay that does not suspend again yields nothing.
fn printed_output(
    context: ProgramContext<'_>,
    execution: &ProgramExecution,
    call_id: &str,
    determinism: DeterminismContext,
) -> ProgramLogs {
    let execution_id = typescript_execution_id(context.message_count(), call_id, execution.round());
    match code_mode::evaluate(evaluation_request(
        context,
        execution.partial_evaluation(),
        &execution_id,
        execution.round(),
        determinism,
        None,
        None,
    )) {
        Ok(EvaluationOutcome::PartialEvaluation { logs, .. }) => logs,
        _ => ProgramLogs::default(),
    }
}

/// The evaluation of one program round under the session's settings, by
/// the round's deadline (`round_deadline`).
fn evaluation_request<'a>(
    context: ProgramContext<'a>,
    partial_evaluation: &'a PartialEvaluation,
    execution_id: &'a str,
    round: u32,
    determinism: DeterminismContext,
    budget_error: Option<Value>,
    settlement: Option<&'a mut dyn code_mode::RoundSettlement>,
) -> EvaluationRequest<'a> {
    let settings = context.settings();
    EvaluationRequest {
        partial_evaluation,
        tools: context.descriptors(),
        agent_types: context.agent_types(),
        execution_id,
        round,
        determinism,
        max_program_effects: settings.max_effects,
        max_program_operations: settings.max_operations,
        budget_error,
        deadline: round_deadline(context),
        settlement,
    }
}

/// The deadline of a round Core starts now. When the Host set
/// `max_round_ms`, its thread has a deadline of its own, so the round's
/// deadline is shared with every other evaluation of the current `apply`.
/// Otherwise the round gets the default limit from now, as before
/// `max_round_ms` existed.
fn round_deadline(context: ProgramContext<'_>) -> RoundDeadline {
    let settings = context.settings();
    if settings.max_round_ms.is_some() {
        RoundDeadline::for_current_apply(settings.round_deadline())
    } else {
        RoundDeadline::from_now(settings.round_deadline())
    }
}

/// A short list of a stopped program's calls, so the model can continue from
/// where the program stopped instead of running it again. It lists tool calls
/// and `console.log` lines in program order, by name and index, never with
/// their results, and merges consecutive entries with the same name and
/// status. `log_positions` places each log line among `tool_state`;
/// `pending_status` places the operations that had not settled yet. `None`
/// when the program made no tool calls.
fn program_call_summary(
    tool_state: &[ToolStateItem],
    log_positions: &[usize],
    display_name: impl Fn(&str) -> String,
    pending_status: impl Fn(&str) -> CallStatus,
) -> Option<String> {
    let mut entries: Vec<SummaryEntry> = Vec::new();
    let mut push = |name: String, status: Option<CallStatus>, index: usize| {
        if let Some(last) = entries.last_mut()
            && last.name == name
            && last.status == status
        {
            last.last = index;
            return;
        }
        entries.push(SummaryEntry {
            name,
            status,
            first: index,
            last: index,
        });
    };
    let mut call_index = 0;
    let mut log_index = 0;
    let mut logs = log_positions.iter().peekable();
    for (position, item) in tool_state.iter().enumerate() {
        let state = &item.state;
        while logs.next_if(|logged_at| **logged_at <= position).is_some() {
            log_index += 1;
            push(CONSOLE_LOG.to_string(), None, log_index);
        }
        let (kind, function, status) = match state {
            ToolState::Resolved { kind, function, .. } => (kind, function, CallStatus::Done),
            ToolState::Rejected {
                kind,
                function,
                error,
                ..
            } => (kind, function, rejected_status(error)),
            ToolState::Pending {
                kind, id, function, ..
            } => (kind, function, pending_status(id)),
        };
        if !matches!(kind, ToolKind::External) {
            continue;
        }
        call_index += 1;
        push(display_name(&function.name), Some(status), call_index);
    }
    for _ in logs {
        log_index += 1;
        push(CONSOLE_LOG.to_string(), None, log_index);
    }
    if call_index == 0 {
        return None;
    }

    let mut lines = vec!["Calls, in order:".to_string()];
    if entries.len() <= MAX_SUMMARY_ENTRIES {
        lines.extend(entries.iter().map(SummaryEntry::line));
    } else {
        let tail_start = entries.len() - (MAX_SUMMARY_ENTRIES - SUMMARY_HEAD_ENTRIES - 1);
        lines.extend(
            entries[..SUMMARY_HEAD_ENTRIES]
                .iter()
                .map(SummaryEntry::line),
        );
        lines.push(omitted_entries_line(
            &entries[SUMMARY_HEAD_ENTRIES..tail_start],
        ));
        lines.extend(entries[tail_start..].iter().map(SummaryEntry::line));
    }
    if entries
        .iter()
        .any(|entry| entry.status == Some(CallStatus::Done))
    {
        lines.push("Do not repeat done calls; continue with the rest.".to_string());
    }
    Some(truncate_bytes(lines.join("\n"), MAX_SUMMARY_BYTES))
}

/// One line for the entries a long summary leaves out: how many, which call
/// and log indexes they cover, and how many calls have each status.
fn omitted_entries_line(entries: &[SummaryEntry]) -> String {
    let calls = entries
        .iter()
        .filter(|entry| entry.status.is_some())
        .collect::<Vec<_>>();
    let logs = entries
        .iter()
        .filter(|entry| entry.status.is_none())
        .collect::<Vec<_>>();
    let mut parts = Vec::new();
    if let (Some(first), Some(last)) = (calls.first(), calls.last()) {
        let counts = [
            CallStatus::Done,
            CallStatus::Failed,
            CallStatus::Running,
            CallStatus::NotStarted,
        ]
        .into_iter()
        .filter_map(|status| {
            let count = calls
                .iter()
                .filter(|entry| entry.status == Some(status))
                .map(|entry| entry.last - entry.first + 1)
                .sum::<usize>();
            (count > 0).then(|| format!("{count} {}", status.short_label()))
        })
        .collect::<Vec<_>>()
        .join(", ");
        parts.push(format!(
            "calls {}: {counts}",
            index_range(first.first, last.last)
        ));
    }
    if let (Some(first), Some(last)) = (logs.first(), logs.last()) {
        parts.push(format!(
            "{CONSOLE_LOG} {}",
            index_range(first.first, last.last)
        ));
    }
    format!("+{} more entries ({})", entries.len(), parts.join("; "))
}

fn rejected_status(error: &Value) -> CallStatus {
    let name = error.get("name").and_then(Value::as_str);
    // A checkpoint from before ToolError stores the argument validation report
    // itself, without an error code.
    let older_invalid_arguments =
        error.get("type").and_then(Value::as_str) == Some("jsonSchemaArgumentValidationError");
    if older_invalid_arguments || name.is_some_and(|name| UNSTARTED_ERROR_CODES.contains(&name)) {
        return CallStatus::NotStarted;
    }
    CallStatus::Failed
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    match text.char_indices().nth(max_chars) {
        Some((end, _)) => format!("{}…", &text[..end]),
        None => text.to_string(),
    }
}

fn truncate_bytes(mut text: String, max_bytes: usize) -> String {
    if text.len() <= max_bytes {
        return text;
    }
    let mut end = max_bytes - '…'.len_utf8();
    while !text.is_char_boundary(end) {
        end -= 1;
    }
    text.truncate(end);
    text.push('…');
    text
}

fn retained_program_content_with_name(
    tool_state: &[ToolStateItem],
    display_name: impl Fn(&str) -> String,
) -> Vec<ContentBlock> {
    let mut result = Vec::new();
    let mut call_ordinal = 0;
    for item in tool_state {
        let (kind, function, content) = match &item.state {
            ToolState::Resolved {
                kind,
                function,
                content,
                ..
            }
            | ToolState::Rejected {
                kind,
                function,
                content,
                ..
            } => (kind, function, content),
            ToolState::Pending { .. } => continue,
        };
        if !matches!(kind, ToolKind::External) {
            continue;
        }
        call_ordinal += 1;
        let blocks = content
            .iter()
            .filter(|block| !matches!(block.block(), rmcp::model::ContentBlock::Text(_)))
            .filter(|block| model_visible_content_block((*block).clone()).is_some())
            .cloned()
            .collect::<Vec<_>>();
        if blocks.is_empty() {
            continue;
        }
        result.extend(text_content(format!(
            "Additional content from `{}` (call {call_ordinal}):",
            display_name(&function.name)
        )));
        result.extend(blocks);
    }
    result
}

impl ProgramExecution {
    fn within_result_limits(
        &self,
        call: &ExternalToolCall,
        result: ToolResult,
        awaiting_post_hook: bool,
    ) -> ToolResult {
        let result = within_nested_result_limit(result);
        if self.held_result_bytes(call, &result, awaiting_post_hook) <= code_mode::MAX_SOURCE_BYTES
        {
            return result;
        }
        let limit_mib = code_mode::MAX_SOURCE_BYTES / (1024 * 1024);
        result_too_large(
            "program_results_too_large",
            format!(
                "The tool ran, but run_typescript cannot hold its result: together with the results this program already holds it exceeds the {limit_mib} MiB limit for one program. Return only the fields needed from each result, make fewer tool calls in each run_typescript block, or split the work across multiple run_typescript calls."
            ),
            code_mode::MAX_SOURCE_BYTES,
        )
    }

    fn classify_input(
        &self,
        context: ProgramContext<'_>,
        input: ProgramInput,
        now_unix_ms: u64,
    ) -> Result<ClassifiedProgramInput, CoreError> {
        match input {
            ProgramInput::ToolResult {
                action_id,
                result,
                reported_duration_ms,
            } => {
                let pending = self.pending_operation(&action_id).ok_or_else(|| {
                    CoreError::invariant("pending program tool operation was not found")
                })?;
                let call = pending.call.clone();
                let duration_ms = pending.result_duration_ms(reported_duration_ms, now_unix_ms);
                let hook_binding_ids = context.post_hook_binding_ids(&call);
                let awaiting_post_hook = !hook_binding_ids.is_empty();
                let result = self.within_result_limits(&call, result, awaiting_post_hook);
                Ok(if hook_binding_ids.is_empty() {
                    ClassifiedProgramInput {
                        accepted_result: Some(accepted_program_result(
                            call,
                            result.clone(),
                            duration_ms,
                        )),
                        transition: ProgramInputTransition::Resume { action_id, result },
                        warning: None,
                    }
                } else {
                    ClassifiedProgramInput {
                        accepted_result: None,
                        transition: ProgramInputTransition::AwaitPostHook {
                            action_id,
                            hook_binding_ids,
                            result,
                            duration_ms,
                        },
                        warning: None,
                    }
                })
            }
            ProgramInput::ApprovalResult { action_id, result } => {
                let call = self.pending_approval(&action_id).ok_or_else(|| {
                    CoreError::invariant("pending program approval was not found")
                })?;

                Ok(ClassifiedProgramInput {
                    accepted_result: Some(accepted_program_result(
                        call.clone(),
                        result.clone(),
                        None,
                    )),
                    transition: ProgramInputTransition::Resume { action_id, result },
                    warning: None,
                })
            }
            ProgramInput::HookCompleted { action_id, result } => {
                match (self.pending_hook(&action_id), result) {
                    (
                        Some((HookSide::Pre, original)),
                        HookResult::PreToolCall(PreToolCallOutput::Continue {
                            effective_arguments,
                        }),
                    ) => {
                        let effective_call =
                            match context.effective_call(&original.call, effective_arguments)? {
                                EffectiveCall::Valid(effective_call) => effective_call,
                                EffectiveCall::Invalid { detail } => {
                                    let (result, warning) = original
                                        .invalid_pre_hook_arguments(&detail, context.turn_id())?;
                                    return Ok(ClassifiedProgramInput {
                                        warning: Some(warning),
                                        ..ClassifiedProgramInput::resume_after_hook(
                                            action_id,
                                            &original.call,
                                            result,
                                            None,
                                        )
                                    });
                                }
                            };
                        Ok(match context.admit(&effective_call) {
                            Admission::Deny(result) => ClassifiedProgramInput::resume_after_hook(
                                action_id,
                                &effective_call,
                                result,
                                None,
                            ),
                            Admission::Ask(grant_key) => ClassifiedProgramInput {
                                accepted_result: None,
                                transition: ProgramInputTransition::AwaitApprovalAfterPreHook {
                                    action_id,
                                    programmatic_name: context
                                        .resolve_programmatic_name(&effective_call)?,
                                    effective_call,
                                    grant_key,
                                },
                                warning: None,
                            },
                            Admission::Run => match self.clock().fit(
                                &effective_call,
                                context.settings().max_elapsed_ms,
                                now_unix_ms,
                            ) {
                                Ok(sent_call) => ClassifiedProgramInput {
                                    accepted_result: None,
                                    transition: ProgramInputTransition::ContinueAfterPreHook {
                                        action_id,
                                        effective_call,
                                        sent_call,
                                    },
                                    warning: None,
                                },
                                Err(result) => ClassifiedProgramInput::resume_after_hook(
                                    action_id,
                                    &effective_call,
                                    *result,
                                    None,
                                ),
                            },
                        })
                    }
                    (
                        Some((HookSide::Pre, pending)),
                        HookResult::PreToolCall(PreToolCallOutput::Skip { reason }),
                    ) => {
                        let result = skipped_tool_result(reason)?;
                        Ok(ClassifiedProgramInput::resume_after_hook(
                            action_id,
                            &pending.call,
                            result,
                            None,
                        ))
                    }
                    (Some((HookSide::Post, pending)), HookResult::PostToolCall { tool_result }) => {
                        Ok(ClassifiedProgramInput::resume_after_hook(
                            action_id,
                            &pending.call,
                            self.within_result_limits(&pending.call, tool_result, false),
                            pending.run_duration_ms(now_unix_ms),
                        ))
                    }
                    (Some((HookSide::Pre, _)), _) => Err(CoreError::invalid_command(
                        "pre-tool hook requires a pre_tool_call result",
                    )),
                    (Some((HookSide::Post, _)), _) => Err(CoreError::invalid_command(
                        "post-tool hook requires a post_tool_call result",
                    )),
                    (None, _) => Err(CoreError::invariant("pending program hook was not found")),
                }
            }
            ProgramInput::HookFailed { action_id, error } => {
                let (_, pending) = self
                    .pending_hook(&action_id)
                    .ok_or_else(|| CoreError::invariant("pending program hook was not found"))?;
                let result = hook_failure_tool_result(error);
                Ok(ClassifiedProgramInput::resume_after_hook(
                    action_id,
                    &pending.call,
                    result,
                    pending.run_duration_ms(now_unix_ms),
                ))
            }
        }
    }

    pub(crate) fn advance(
        &mut self,
        context: ProgramContext<'_>,
        parent_call: &ToolCall,
        input: ProgramInput,
        determinism: DeterminismContext,
    ) -> Result<ProgramTransition, CoreError> {
        let mut candidate = self.clone();
        let transition = candidate.advance_in_place(context, parent_call, input, determinism)?;
        candidate.sync_clock(determinism.time_unix_ms);
        *self = candidate;
        Ok(transition)
    }

    fn advance_in_place(
        &mut self,
        context: ProgramContext<'_>,
        parent_call: &ToolCall,
        input: ProgramInput,
        determinism: DeterminismContext,
    ) -> Result<ProgramTransition, CoreError> {
        let now_unix_ms = determinism.time_unix_ms;
        let input = match input {
            ProgramInput::ToolResult {
                action_id,
                result,
                reported_duration_ms,
            } => {
                let result = self.settle_sleep_result(
                    &action_id,
                    result,
                    context.settings().max_elapsed_ms,
                    now_unix_ms,
                );
                ProgramInput::ToolResult {
                    action_id,
                    result,
                    reported_duration_ms,
                }
            }
            input => input,
        };
        let ClassifiedProgramInput {
            accepted_result,
            transition,
            warning,
        } = self.classify_input(context, input, now_unix_ms)?;
        let mut accepted_results = Vec::from_iter(accepted_result);
        let advance = match transition {
            ProgramInputTransition::Resume { action_id, result } => {
                match self.resolve_pending(&action_id, result)? {
                    None => Ok(ProgramAdvance::Pending {
                        actions: Vec::new(),
                    }),
                    Some(continuation) => {
                        let (outcome, actions) = drive_program_execution(
                            context,
                            parent_call,
                            continuation,
                            determinism,
                            &mut accepted_results,
                        )?;
                        match outcome {
                            ProgramOutcome::Pending(execution) => {
                                let unknown = std::mem::take(&mut self.unknown);
                                *self = (*execution).with_unknown(unknown);
                                Ok(ProgramAdvance::Pending { actions })
                            }
                            ProgramOutcome::Completed(completed) if actions.is_empty() => {
                                Ok(ProgramAdvance::Completed { completed })
                            }
                            ProgramOutcome::Completed(_) => Err(CoreError::invariant(
                                "completed program execution produced pending actions",
                            )),
                        }
                    }
                }
            }
            ProgramInputTransition::AwaitPostHook {
                action_id,
                hook_binding_ids,
                result,
                duration_ms,
            } => {
                let action = self.await_post_hook(
                    &action_id,
                    hook_binding_ids,
                    result,
                    duration_ms,
                    context.turn_id(),
                )?;
                Ok(ProgramAdvance::Pending {
                    actions: vec![action],
                })
            }
            ProgramInputTransition::AwaitApprovalAfterPreHook {
                action_id,
                effective_call,
                grant_key,
                programmatic_name,
            } => {
                let approval = self.await_approval_after_pre_hook(
                    &action_id,
                    effective_call,
                    grant_key,
                    programmatic_name,
                    context.turn_id(),
                )?;

                Ok(ProgramAdvance::Pending {
                    actions: vec![approval],
                })
            }
            ProgramInputTransition::ContinueAfterPreHook {
                action_id,
                effective_call,
                sent_call,
            } => {
                let action = self.continue_after_pre_hook(
                    &action_id,
                    &effective_call,
                    sent_call,
                    now_unix_ms,
                    context.turn_id(),
                )?;
                Ok(ProgramAdvance::Pending {
                    actions: vec![action],
                })
            }
        }?;
        Ok(ProgramTransition {
            advance,
            accepted_results,
            warning,
        })
    }
}

fn accepted_program_result(
    call: ExternalToolCall,
    result: ToolResult,
    duration_ms: Option<u64>,
) -> AcceptedProgramResult {
    AcceptedProgramResult {
        action_id: call.action_id,
        operation_id: call.call_id,
        call: call.call,
        result,
        duration_ms,
    }
}

/// Largest serialized nested result a program receives; see
/// `within_nested_result_limit`.
const NESTED_RESULT_LIMIT_BYTES: usize = 8 * 1024 * 1024;

/// Quick fix for a trap that left sessions unable to resume: a large nested
/// result was copied into the post-tool hook input and output, the checkpoint,
/// and the Runtime's journal before the program could use it, which could push
/// a stored document past the Runtime's 64 MiB size limit. Such a result now
/// becomes a small failure the program can catch, on arrival and after the
/// post-tool hook.
///
/// The limit is half the 16 MiB replay limit because the Runtime records one
/// result several times between two journal compactions; 8 MiB keeps that
/// within its size limit, and V8 already runs out of memory replaying values
/// of that size.
///
/// This deliberately bounds one result only; `within_result_limits` also bounds
/// their sum. Neither covers direct calls or results the Runtime journals
/// before Core sees them. Passing large results by reference
/// is the intended complete solution.
fn within_nested_result_limit(result: ToolResult) -> ToolResult {
    if serialized_len(&result) <= NESTED_RESULT_LIMIT_BYTES {
        return result;
    }
    let limit_mib = NESTED_RESULT_LIMIT_BYTES / (1024 * 1024);
    result_too_large(
        "tool_result_too_large",
        format!(
            "The tool ran, but its result is too large to return to run_typescript: it exceeds the {limit_mib} MiB limit. Request a smaller result by filtering, paginating, or narrowing the query, or split the work across multiple run_typescript calls."
        ),
        NESTED_RESULT_LIMIT_BYTES,
    )
}

fn result_too_large(code: &str, message: String, limit_bytes: usize) -> ToolResult {
    hook_failure_tool_result(ProtocolError {
        code: code.to_string(),
        message,
        retryable: false,
        details: json!({ "limit_bytes": limit_bytes }),
    })
}

pub(super) fn serialized_len(value: &impl serde::Serialize) -> usize {
    json_len(value).expect("program state serializes")
}

/// A replay-stable identity for one TypeScript evaluation.
///
/// Derived from the context length rather than a counter so that replaying the
/// same command sequence produces the same id, which V8 replay depends on.
pub(crate) fn typescript_execution_id(message_count: usize, call_id: &str, round: u32) -> String {
    format!("typescript:{message_count}:{call_id}:{round}")
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::super::round_deadline::ApplyClock;
    use super::*;
    use crate::core::features::programmatic_tool_calling::ManualClock;
    use crate::core::features::programmatic_tool_calling::model::ToolFunction;
    use crate::core::testing::*;
    use crate::core::wire::content::{
        Annotations, ImageContent, MetaObject, Resource, Role as ContentRole,
    };

    /// An external call `name` with call number `call`, in the given state.
    fn summary_call(call: usize, name: &str, status: CallStatus) -> ToolStateItem {
        let id = format!("operation-{call}");
        let function = ToolFunction {
            unknown: Default::default(),
            name: name.to_string(),
            arguments: json!({}),
        };
        ToolStateItem::from(match status {
            CallStatus::Done => ToolState::Resolved {
                kind: ToolKind::External,
                id,
                function,
                result: json!({}),
                content: Vec::new(),
                unknown: Default::default(),
            },
            CallStatus::Failed => ToolState::Rejected {
                kind: ToolKind::External,
                id,
                function,
                error: json!({"name": "ToolError", "message": "exit code 1"}),
                content: Vec::new(),
                unknown: Default::default(),
            },
            CallStatus::Running | CallStatus::NotStarted => ToolState::Pending {
                kind: ToolKind::External,
                id,
                function,
            },
        })
    }

    fn call_summary(tool_state: &[ToolStateItem], log_positions: &[usize]) -> Option<String> {
        program_call_summary(
            tool_state,
            log_positions,
            |name| format!("tools.{name}"),
            |id| {
                if id == "operation-12" {
                    CallStatus::Running
                } else {
                    CallStatus::NotStarted
                }
            },
        )
    }

    #[test]
    fn call_summary_merges_calls_and_places_log_lines() {
        let mut tool_state = Vec::new();
        for call in 1..=6 {
            tool_state.push(summary_call(
                call,
                "file_system.read_file",
                CallStatus::Done,
            ));
        }
        tool_state.push(summary_call(7, "file_system.bash", CallStatus::Failed));
        for call in 8..=10 {
            tool_state.push(summary_call(call, "file_system.edit", CallStatus::Done));
        }
        tool_state.push(summary_call(11, "file_system.read_file", CallStatus::Done));
        tool_state.push(summary_call(12, "file_system.bash", CallStatus::Running));
        for call in 13..=15 {
            tool_state.push(summary_call(
                call,
                "file_system.write_file",
                CallStatus::NotStarted,
            ));
        }

        assert_eq!(
            call_summary(&tool_state, &[0, 7, 7]).unwrap(),
            "Calls, in order:
console.log 1
tools.file_system.read_file 1-6: done
tools.file_system.bash 7: failed, check effects
console.log 2-3
tools.file_system.edit 8-10: done
tools.file_system.read_file 11: done
tools.file_system.bash 12: still running, check effects
tools.file_system.write_file 13-15: never started
Do not repeat done calls; continue with the rest."
        );
        assert_eq!(call_summary(&[], &[0]), None);
    }

    #[test]
    fn a_call_rejected_for_invalid_arguments_never_started() {
        let rejected = |name: &str, details: Value| ToolState::Rejected {
            kind: ToolKind::External,
            id: "operation-1".to_string(),
            function: ToolFunction {
                unknown: Default::default(),
                name: "self.sleep".to_string(),
                arguments: json!({}),
            },
            error: json!({"name": name, "message": "rejected", "details": details}),
            content: Vec::new(),
            unknown: Default::default(),
        };
        let invalid = rejected(
            "invalid_arguments",
            json!({"type": "jsonSchemaArgumentValidationError"}),
        );
        // A built-in tool's domain check, such as a spawn `turns` of `3.0`,
        // gives no details; the Runtime's check gives its own.
        let invalid_builtin = rejected("invalid_arguments", Value::Null);
        let invalid_in_runtime = rejected(
            "invalid_arguments",
            json!({"tool": "self.sleep", "errors": []}),
        );
        let failed = rejected("tool_failed", json!({}));
        let older_report = ToolState::Rejected {
            kind: ToolKind::External,
            id: "operation-1".to_string(),
            function: ToolFunction {
                unknown: Default::default(),
                name: "self.sleep".to_string(),
                arguments: json!({}),
            },
            error: json!({"type": "jsonSchemaArgumentValidationError"}),
            content: Vec::new(),
            unknown: Default::default(),
        };

        assert_eq!(
            call_summary(&[invalid.into()], &[]).unwrap(),
            "Calls, in order:\ntools.self.sleep 1: never started"
        );
        for call in [invalid_builtin, invalid_in_runtime, older_report] {
            assert_eq!(
                call_summary(&[call.into()], &[]).unwrap(),
                "Calls, in order:\ntools.self.sleep 1: never started"
            );
        }
        assert!(
            call_summary(&[failed.into()], &[])
                .unwrap()
                .ends_with("tools.self.sleep 1: failed, check effects")
        );
    }

    #[test]
    fn long_call_summary_keeps_its_first_and_last_entries() {
        let tool_state = (1..=40)
            .map(|call| {
                let name = if call % 2 == 1 {
                    "file_system.read_file"
                } else {
                    "file_system.write_file"
                };
                summary_call(call, name, CallStatus::Done)
            })
            .collect::<Vec<_>>();

        let summary = call_summary(&tool_state, &[12]).unwrap();

        let lines = summary.lines().collect::<Vec<_>>();
        assert_eq!(lines.len(), 26);
        assert_eq!(lines[8], "tools.file_system.write_file 8: done");
        assert_eq!(
            lines[9],
            "+18 more entries (calls 9-25: 17 done; console.log 1)"
        );
        assert_eq!(lines[10], "tools.file_system.write_file 26: done");
        assert_eq!(lines[24], "tools.file_system.write_file 40: done");
    }

    fn advance_tool_result(state: HarnessState, action_id: String, result: ToolResult) -> Step {
        let call_id = state
            .pending_tool_call_id(&action_id)
            .expect("test requires a pending program operation")
            .to_string();
        let command = match result {
            result @ ToolResult::Success { .. } => HarnessCommand::ToolSucceeded {
                action_id,
                call_id,
                result,
                duration_ms: None,
            },
            result @ ToolResult::Failure { .. } => HarnessCommand::ToolFailed {
                action_id,
                call_id,
                result,
                duration_ms: None,
            },
        };
        advance(state, command).unwrap()
    }

    #[test]
    fn direct_and_programmatic_calls_select_the_same_hook_bindings() {
        let mut config = config();
        add_tool_hook(
            &mut config,
            "read-hook",
            HookPoint::PreToolCall,
            0,
            HookToolTarget::Filesystem,
            "file_system.read_file",
        );
        let direct = advance_llm(
            started_with(config.clone()),
            assistant_tool("read_file", json!({"path": "direct.txt"})),
        );
        let programmatic = advance_llm(
            started_with(config),
            assistant_tool(
                "run_typescript",
                json!({"code": "async function main() { return tools.file_system.read_file({ path: 'programmatic.txt' }); }"}),
            ),
        );

        let selected = |action: Option<Action>| match action {
            Some(Action::Hook {
                hook_binding_ids,
                call: HookCall::PreToolCall { tool_call },
                ..
            }) => (
                hook_binding_ids,
                tool_call.call.hook_tool_key().qualified_name,
            ),
            action => panic!("expected a pre-tool hook action, got {action:?}"),
        };
        assert_eq!(selected(direct.effect), selected(programmatic.effect));
    }

    #[test]
    fn routes_programmatic_filesystem_effects_then_replays_typescript() {
        let step = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({"code": "async function main() { return tools.file_system.read_file({ path: 'a.txt' }); }"}),
            ),
        );
        let Some(Action::RuntimeBuiltinTool {
            effect_id,
            operation_id,
            call,
            ..
        }) = step.effect
        else {
            panic!("expected a filesystem effect");
        };
        assert_eq!(
            call.name,
            crate::core::tools::external::RuntimeBuiltinToolName::FileSystemReadFile
        );

        let step = advance_tool(
            step.state,
            effect_id.clone(),
            json!({"content": "hello"}),
            None,
        );
        assert_eq!(
            step.accepted_tool_result,
            Some(AcceptedToolResult {
                turn_id: "turn-1".to_string(),
                action_id: effect_id,
                operation_id,
                result: ToolResult::Success {
                    content: Vec::new(),
                    structured_content: StructuredContent::present(json!({"content": "hello"})),
                    meta: None,
                },
            })
        );
        assert!(matches!(step.effect, Some(Action::Completion { .. })));
        assert!(message_text(step.state.context.messages().last().unwrap()).contains("hello"));
    }

    ///
    /// *Prepare*: A program makes a tool call, then loops forever after the result arrives.
    /// *Do*: Settle the tool call, so the program resumes, and once it runs, advance the clock
    /// past its round deadline.
    /// *Assert*: The Turn goes on: the model gets a failed program result that lists the done
    /// call and says not to repeat it, and the Runtime records the settled call.
    ///
    #[test]
    fn a_program_past_the_deadline_after_a_tool_call_ends_with_a_result_that_lists_the_done_call() {
        // Prepare
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({"code": "async function main() { await tools.file_system.read_file({ path: 'a.txt' }); while (true) {} }"}),
            ),
        );
        let action_id = awaiting_action_id(&first.state);
        let mut state = first.state;
        edit_config(&mut state, |config| {
            config.settings.tools.programmatic.max_round_ms = Some(300);
        });
        let manual = ManualClock::new();

        // Do
        let step = std::thread::scope(|scope| {
            let apply = scope.spawn(|| {
                // `HarnessSession::apply` starts this clock in production.
                let _clock = ApplyClock::start_at(manual.now(), manual.clock());
                advance_tool(state, action_id.clone(), json!({"content": "hello"}), None)
            });
            code_mode::wait_for_a_running_program(&manual);
            manual.advance(Duration::from_millis(300));
            apply.join().unwrap()
        });

        // Assert
        assert!(matches!(step.effect, Some(Action::Completion { .. })));
        let message = step.state.context.messages().last().unwrap();
        assert_eq!(message_role(&message.message), Role::Tool);
        let text = message_text(message);
        assert!(text.contains("execution limit"), "{text}");
        assert!(
            text.contains("tools.file_system.read_file 1: done"),
            "{text}"
        );
        assert!(text.contains("Do not repeat done calls"), "{text}");
        assert_eq!(
            step.accepted_tool_result.map(|accepted| accepted.action_id),
            Some(action_id)
        );
    }

    /// *Prepare*: A session whose round deadline is 300 ms on a manual clock,
    /// and a completion with two sibling `run_typescript` calls: the first
    /// spins forever, the second reads a file.
    /// *Do*: Apply the completion, and once the first program runs, advance
    /// the clock to the deadline.
    /// *Assert*: Both calls end with the 0.3 s execution-limit error and the
    /// second never runs: the spinning sibling used the deadline they share,
    /// so no file read starts. With a deadline for each call, the second would
    /// start its read and the one apply would run for twice the limit.
    #[test]
    fn sibling_programs_in_one_apply_share_one_round_deadline() {
        // Prepare
        let mut state = started();
        edit_config(&mut state, |config| {
            config.settings.tools.programmatic.max_round_ms = Some(300);
        });
        let message = assistant_tools(vec![
            (
                "spinning",
                "run_typescript",
                json!({"code": "async function main() { while (true) {} }"}),
            ),
            (
                "reading",
                "run_typescript",
                json!({
                    "code": "async function main() { return tools.file_system.read_file({ path: 'a.txt' }); }"
                }),
            ),
        ]);

        let manual = ManualClock::new();

        // Do
        let step = std::thread::scope(|scope| {
            let apply = scope.spawn(|| {
                // `HarnessSession::apply` starts this clock in production.
                let _clock = ApplyClock::start_at(manual.now(), manual.clock());
                advance_llm(state, message)
            });
            code_mode::wait_for_a_running_program(&manual);
            manual.advance(Duration::from_millis(300));
            apply.join().unwrap()
        });

        // Assert
        assert!(
            step.effects
                .iter()
                .all(|effect| !matches!(effect, Action::RuntimeBuiltinTool { .. })),
            "{:?}",
            step.effects
        );
        assert!(matches!(step.effect, Some(Action::Completion { .. })));
        let results = step
            .state
            .context
            .messages()
            .iter()
            .filter_map(|stored| match &stored.message {
                Message::Tool { tool_call_id, .. } => {
                    Some((tool_call_id.clone(), message_text(stored)))
                }
                _ => None,
            })
            .collect::<Vec<_>>();
        assert_eq!(
            results
                .iter()
                .map(|(id, _)| id.as_str())
                .collect::<Vec<_>>(),
            ["spinning", "reading"]
        );
        for (id, text) in &results {
            assert!(text.contains("its 0.3 s execution limit"), "{id}: {text}");
        }
        // The spinning program ran too long; the reading one never ran.
        assert!(results[0].1.contains("exceeded its"), "{}", results[0].1);
        assert!(
            results[1].1.contains("had no time left to run"),
            "{}",
            results[1].1
        );
    }

    /// *Prepare*: A program waiting for a file read, which reads another file
    /// once it returns, in a session with `max_round_ms` unset or set to 1 s.
    /// *Do*: Apply the read result in an `apply` whose clock started 3 s
    /// earlier on a manual clock, longer than either limit, as when earlier rounds of the same input
    /// (sibling programs, replays after Core-settled calls) took that long.
    /// *Assert*: Unset, the round gets the full default limit from its own
    /// start and asks for the next read: rounds share a deadline only when
    /// the Host set `max_round_ms`. At 1 s, the round finds the shared
    /// deadline passed and ends with the execution-limit error.
    #[rstest::rstest]
    #[case::unset(None, true)]
    #[case::host_limit(Some(1_000), false)]
    fn rounds_share_the_apply_deadline_only_under_a_host_round_limit(
        #[case] max_round_ms: Option<u64>,
        #[case] reads_on: bool,
    ) {
        // Prepare
        let message = assistant_tools(vec![(
            "reader",
            "run_typescript",
            json!({
                "code": "async function main() { await tools.file_system.read_file({ path: 'first.txt' }); return tools.file_system.read_file({ path: 'second.txt' }); }"
            }),
        )]);
        let mut state = started();
        edit_config(&mut state, |config| {
            config.settings.tools.programmatic.max_round_ms = max_round_ms;
        });
        let manual = ManualClock::new();
        let first = {
            let _clock = ApplyClock::start_at(manual.now(), manual.clock());
            advance_llm(state, message)
        };
        let read_id = match first.effects.as_slice() {
            [Action::RuntimeBuiltinTool { effect_id, .. }] => effect_id.clone(),
            effects => panic!("expected one programmatic tool effect, got {effects:?}"),
        };

        // Do
        let started = manual.now();
        manual.advance(Duration::from_secs(3));
        let after_read = {
            let _clock = ApplyClock::start_at(started, manual.clock());
            advance_tool(first.state, read_id, json!({"content": "first"}), None)
        };

        // Assert
        let second_read = after_read.effects.iter().any(|effect| {
            matches!(effect, Action::RuntimeBuiltinTool { call, .. } if call.arguments["path"] == "second.txt")
        });
        assert_eq!(second_read, reads_on, "{:?}", after_read.effects);
        let result = after_read
            .state
            .context
            .messages()
            .iter()
            .find(|stored| {
                matches!(&stored.message, Message::Tool { tool_call_id, .. } if tool_call_id == "reader")
            })
            .map(message_text);
        if reads_on {
            assert!(result.is_none(), "{result:?}");
        } else {
            let text = result.expect("the program ends in this input");
            assert!(text.contains("its 1 s execution limit"), "{text}");
        }
    }

    /// *Prepare*: A permission policy that denies `file_system.read_file`, in
    /// a session with `max_round_ms` set or unset, where Core settles rounds
    /// by replaying the program, as it does when it cannot settle them while
    /// the program runs.
    /// *Do*: Run a program that makes five reads one after another, on a
    /// manual clock no deadline passes on.
    /// *Assert*: Core settles the five denied rounds and the last one in one
    /// apply. Under the Host's round limit they share one deadline and take
    /// one isolate permit between them; unset, each of the six rounds has its
    /// own deadline and waits for its own permit.
    #[rstest::rstest]
    #[case::host_limit(Some(2_000), 1)]
    #[case::unset(None, 6)]
    fn denied_rounds_share_an_isolate_permit_only_under_a_host_round_limit(
        #[case] max_round_ms: Option<u64>,
        #[case] permits_taken: usize,
    ) {
        // Prepare
        let mut state = started();
        edit_config(&mut state, |config| {
            config.settings.tools.programmatic.max_round_ms = max_round_ms;
            config.settings.tools.permissions = Some(
                serde_json::from_value(json!({
                    "rules": [{
                        "tools": ["file_system.read_file"],
                        "decision": "deny",
                        "allowlist": [],
                        "denylist": [],
                        "sensitive": [],
                    }],
                    "default": "allow",
                }))
                .unwrap(),
            );
        });
        let message = assistant_tool(
            "run_typescript",
            json!({
                "code": "async function main() { let denied = 0; for (let i = 0; i < 5; i += 1) { try { await tools.file_system.read_file({ path: 'a.txt' }); } catch (error) { denied += 1; } } return denied; }"
            }),
        );
        let _replay = settle_rounds_by_replay();
        let taken_before = code_mode::isolate_permits_taken_on_this_thread();

        let manual = ManualClock::new();

        // Do
        // `HarnessSession::apply` starts this clock in production.
        let step = {
            let _clock = ApplyClock::start_at(manual.now(), manual.clock());
            advance_llm(state, message)
        };

        // Assert
        assert_eq!(
            code_mode::isolate_permits_taken_on_this_thread() - taken_before,
            permits_taken
        );
        let result = step
            .state
            .context
            .messages()
            .iter()
            .find_map(|stored| match &stored.message {
                Message::Tool { .. } => Some(message_text(stored)),
                _ => None,
            })
            .expect("the program's result");
        assert_eq!(result, "5");
    }

    /// *Prepare*: A round Core cut, and programs that throw errors named or coded like a cut.
    /// *Do*: Build each one's `run_typescript` result.
    /// *Assert*: Only Core's cut carries a cut code; a program's own error with that name or
    /// code gets `ExecutionError`, and one named `ExecutionTimeoutError` keeps its name.
    #[rstest::rstest]
    #[case::core_cut(
        CodeResult::RoundCut {
            error: json!({"name": "ExecutionTimeoutError", "message": "cut"}),
            cut: RoundCut::RanPastDeadline,
        },
        "program_round_deadline_exceeded"
    )]
    #[case::core_cut_before_running(
        CodeResult::RoundCut {
            error: json!({"name": "ExecutionTimeoutError", "message": "cut"}),
            cut: RoundCut::NoTimeLeft,
        },
        "program_round_no_time_left"
    )]
    #[case::thrown_cut_name(
        CodeResult::Error { error: json!({"name": "program_round_deadline_exceeded", "message": "mine"}) },
        "ExecutionError"
    )]
    #[case::thrown_tool_error_with_a_cut_code(
        CodeResult::Error {
            error: json!({"name": "ToolError", "code": "program_round_no_time_left", "message": "mine"}),
        },
        "ExecutionError"
    )]
    #[case::thrown_timeout_class(
        CodeResult::Error { error: json!({"name": "ExecutionTimeoutError", "message": "mine"}) },
        "ExecutionTimeoutError"
    )]
    fn only_a_round_core_cut_carries_a_cut_code(#[case] result: CodeResult, #[case] code: &str) {
        // Do
        let tool_result =
            completed_program_tool_result(&[], &ProgramLogs::default(), &[], result).unwrap();

        // Assert
        let ToolResult::Failure { error, .. } = tool_result else {
            panic!("expected a failure, got {tool_result:?}");
        };
        assert_eq!(error.code, code);
    }

    #[test]
    fn promise_all_dispatches_sibling_programmatic_effects_and_accepts_out_of_order_results() {
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { const [first, second] = await Promise.all([tools.file_system.read_file({ path: 'first.txt' }), tools.file_system.read_file({ path: 'second.txt' })]); return { first, second }; }"
                }),
            ),
        );
        let actions = first
            .effects
            .iter()
            .map(|effect| match effect {
                Action::RuntimeBuiltinTool {
                    effect_id, call, ..
                } => (
                    effect_id.clone(),
                    call.arguments["path"].as_str().unwrap().to_string(),
                ),
                effect => panic!("expected programmatic tool effect, got {effect:?}"),
            })
            .collect::<Vec<_>>();
        assert_eq!(
            actions
                .iter()
                .map(|(_, path)| path.as_str())
                .collect::<Vec<_>>(),
            ["first.txt", "second.txt"]
        );

        let second = advance_tool(
            first.state,
            actions[1].0.clone(),
            json!({"content": "second"}),
            None,
        );
        assert!(second.effects.is_empty());
        assert!(second.effect.is_none());

        let completed = advance_tool(
            second.state,
            actions[0].0.clone(),
            json!({"content": "first"}),
            None,
        );
        assert!(matches!(completed.effect, Some(Action::Completion { .. })));
        let content = message_text(completed.state.context.messages().last().unwrap());
        assert!(content.contains("first") && content.contains("second"));
    }

    #[test]
    fn multiple_run_typescript_calls_own_independent_execution_frames() {
        let message = assistant_tools(vec![
            (
                "program-1",
                "run_typescript",
                json!({
                    "code": "async function main() { return tools.file_system.read_file({ path: 'first.txt' }); }"
                }),
            ),
            (
                "program-2",
                "run_typescript",
                json!({
                    "code": "async function main() { return tools.file_system.read_file({ path: 'second.txt' }); }"
                }),
            ),
        ]);
        let first = advance_llm(started(), message);
        let actions = first
            .effects
            .iter()
            .map(|effect| match effect {
                Action::RuntimeBuiltinTool {
                    effect_id, call, ..
                } => (
                    effect_id.clone(),
                    call.arguments["path"].as_str().unwrap().to_string(),
                ),
                effect => panic!("expected programmatic tool effect, got {effect:?}"),
            })
            .collect::<Vec<_>>();
        assert_eq!(actions.len(), 2);

        let second = advance_tool(
            first.state,
            actions[1].0.clone(),
            json!({"content": "second"}),
            None,
        );
        let completed = advance_tool(
            second.state,
            actions[0].0.clone(),
            json!({"content": "first"}),
            None,
        );

        assert!(matches!(completed.effect, Some(Action::Completion { .. })));
        assert_eq!(
            completed
                .state
                .context
                .messages()
                .iter()
                .filter_map(|stored| match &stored.message {
                    Message::Tool { tool_call_id, .. } => Some(tool_call_id.as_str()),
                    _ => None,
                })
                .collect::<Vec<_>>(),
            ["program-1", "program-2"]
        );
    }

    ///
    /// *Prepare*: A nested result contains result metadata and a user-only image with annotations.
    /// *Do*: Commit the result and allow `run_typescript` to finish.
    /// *Assert*: The committed external result stays exact while model context contains only the
    /// structured value.
    ///
    #[test]
    fn programmatic_tool_results_preserve_client_data_outside_model_context() {
        // Prepare
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { return tools.file_system.read_file({ path: 'secret.txt' }); }"
                }),
            ),
        );
        let action_id = awaiting_action_id(&first.state);
        let result = ToolResult::Success {
            content: vec![crate::core::wire::content::ContentBlock::from(
                rmcp::model::ContentBlock::Image(
                    ImageContent::new("dXNlci1vbmx5", "image/png")
                        .with_annotations(
                            Annotations::default()
                                .with_audience(vec![ContentRole::User])
                                .with_priority(0.5),
                        )
                        .with_meta(MetaObject(
                            json!({"block": "client-visible"})
                                .as_object()
                                .expect("block metadata fixture is an object")
                                .clone(),
                        )),
                ),
            )],
            structured_content: StructuredContent::present(json!({"content": "visible"})),
            meta: Some(
                json!({"result": "client-visible"})
                    .as_object()
                    .expect("result metadata fixture is an object")
                    .clone(),
            ),
        };

        // Do
        let call_id = first
            .state
            .pending_tool_call_id(&action_id)
            .expect("test requires a pending program operation")
            .to_string();
        let completed = advance(
            first.state,
            HarnessCommand::ToolSucceeded {
                action_id,
                call_id,
                result: result.clone(),
                duration_ms: None,
            },
        )
        .unwrap();

        // Assert
        assert_eq!(completed.accepted_tool_result.unwrap().result, result);
        assert_eq!(
            message_content(&completed.state.context.messages().last().unwrap().message),
            text_content(r#"{"content":"visible"}"#)
        );
    }

    ///
    /// *Prepare*: A program returns structured data from a tool whose content also contains a
    /// large text fallback and an image.
    /// *Do*: Complete the nested tool call and let `run_typescript` finish normally.
    /// *Assert*: The model receives the compact final JSON and provenance-labeled image, but not
    /// the nested text fallback.
    ///
    #[test]
    fn ordinary_program_results_keep_structured_output_and_only_rich_nested_content() {
        // Prepare
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { const result = await tools.file_system.read_file({ path: 'report.txt' }); return { content: result.content }; }"
                }),
            ),
        );
        let action_id = awaiting_action_id(&first.state);
        let image = ContentBlock::image("aW1hZ2U=", "image/png");
        let result = ToolResult::Success {
            content: vec![
                ContentBlock::text("large intermediary text".to_string()),
                image.clone(),
            ],
            structured_content: StructuredContent::present(json!({"content": "summary"})),
            meta: None,
        };

        // Do
        let completed = advance_tool_result(first.state, action_id, result);

        // Assert
        let message = &completed.state.context.messages().last().unwrap().message;
        assert!(matches!(
            message,
            Message::Tool {
                outcome: ToolOutcome::Success,
                meta: None,
                ..
            }
        ));
        assert_eq!(
            message_content(message),
            vec![
                ContentBlock::text(r#"{"content":"summary"}"#.to_string()),
                ContentBlock::text(
                    "Additional content from `tools.file_system.read_file` (call 1):",
                ),
                image,
            ]
        );
        assert!(!message_text(message).contains("large intermediary text"));
    }

    ///
    /// *Prepare*: A rich-only nested result enters the sandbox as image and resource-link blocks.
    /// *Do*: The program filters the array to images and returns it.
    /// *Assert*: The returned images replace the whole outer result without JSON or automatically
    /// retained sibling blocks.
    ///
    #[test]
    fn returned_content_blocks_authoritatively_replace_automatic_aggregation() {
        // Prepare
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { const blocks = await tools.file_system.read_file({ path: 'image.bin' }); return blocks.filter((block) => block.type === 'image'); }"
                }),
            ),
        );
        let action_id = awaiting_action_id(&first.state);
        let image = ContentBlock::image("aW1hZ2U=", "image/png");
        let resource = ContentBlock::resource_link(
            Resource::new("resource://report", "report").with_mime_type("application/pdf"),
        );
        let result = ToolResult::Success {
            content: vec![image.clone(), resource],
            structured_content: StructuredContent::Absent,
            meta: None,
        };

        // Do
        let completed = advance_tool_result(first.state, action_id, result);

        // Assert
        let message = &completed.state.context.messages().last().unwrap().message;
        assert_eq!(message_content(message), vec![image]);
    }

    ///
    /// *Prepare*: A nested result without structured content holds visible text, and a user-only
    /// image, resource link and text, the image with block metadata.
    /// *Do*: The program returns the tool's value inside an object, as JSON.
    /// *Assert*: The model reads only the visible block, without its metadata.
    ///
    #[test]
    fn user_only_nested_blocks_and_block_metadata_never_reach_the_program_value() {
        // Prepare
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { return { report: await tools.file_system.read_file({ path: 'report.txt' }) }; }"
                }),
            ),
        );
        let action_id = awaiting_action_id(&first.state);
        let content: Vec<ContentBlock> = serde_json::from_value(json!([
            {"type": "text", "text": "Report ready.", "_meta": {"note": "client-only"}},
            {
                "type": "image",
                "data": "aW1hZ2U=",
                "mimeType": "image/png",
                "annotations": {"audience": ["user"]},
                "_meta": {"alt": "user-only image"}
            },
            {
                "type": "resource_link",
                "uri": "https://example.com/user-only-link",
                "name": "user-only-link",
                "annotations": {"audience": ["user"]}
            },
            {"type": "text", "text": "user-only text", "annotations": {"audience": ["user"]}}
        ]))
        .expect("content blocks decode");
        let result = ToolResult::Success {
            content,
            structured_content: StructuredContent::Absent,
            meta: None,
        };

        // Do
        let completed = advance_tool_result(first.state, action_id, result);

        // Assert
        let message = &completed.state.context.messages().last().unwrap().message;
        assert_eq!(
            message_content(message),
            vec![ContentBlock::text(r#"{"report":"Report ready."}"#)]
        );
    }

    ///
    /// *Prepare*: A nested result without structured content holds a resource link the model may
    /// see, with annotations and block metadata.
    /// *Do*: The program returns the tool's value inside an object, as JSON.
    /// *Assert*: The program's value holds the link without its annotations or metadata.
    ///
    #[test]
    fn a_visible_nested_block_reaches_the_program_value_without_its_metadata() {
        // Prepare
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { return { report: await tools.file_system.read_file({ path: 'report.txt' }) }; }"
                }),
            ),
        );
        let action_id = awaiting_action_id(&first.state);
        let content: Vec<ContentBlock> = serde_json::from_value(json!([{
            "type": "resource_link",
            "uri": "https://example.com/report",
            "name": "report",
            "annotations": {"audience": ["assistant"], "priority": 0.5},
            "_meta": {"note": "client-only"}
        }]))
        .expect("content blocks decode");
        let result = ToolResult::Success {
            content,
            structured_content: StructuredContent::Absent,
            meta: None,
        };

        // Do
        let completed = advance_tool_result(first.state, action_id, result);

        // Assert
        let message = &completed.state.context.messages().last().unwrap().message;
        assert_eq!(
            message_content(message).first(),
            Some(&ContentBlock::text(
                r#"{"report":[{"type":"resource_link","uri":"https://example.com/report","name":"report"}]}"#
            ))
        );
    }

    ///
    /// *Prepare*: A program returns an MCP camelCase image block without calling another tool.
    /// *Do*: Complete the `run_typescript` call.
    /// *Assert*: Core accepts and normalizes the block instead of treating the array as JSON text.
    ///
    #[test]
    fn returned_content_blocks_accept_mcp_camel_case_fields() {
        // Prepare
        let code = "async function main() { return [{ type: 'image', data: 'aW1hZ2U=', mimeType: 'image/png' }]; }";

        // Do
        let completed = advance_llm(
            started(),
            assistant_tool("run_typescript", json!({"code": code})),
        );

        // Assert
        assert_eq!(
            message_content(&completed.state.context.messages().last().unwrap().message),
            vec![ContentBlock::image("aW1hZ2U=", "image/png")]
        );
    }

    ///
    /// *Prepare*: Two sibling operations each return structured data and an image.
    /// *Do*: Resolve the second operation before the first.
    /// *Assert*: Retained rich content follows source-program order rather than completion order.
    ///
    #[test]
    fn parallel_rich_content_preserves_program_order() {
        // Prepare
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { const [first, second] = await Promise.all([tools.file_system.read_file({ path: 'first.txt' }), tools.file_system.read_file({ path: 'second.txt' })]); return { first: first.content, second: second.content }; }"
                }),
            ),
        );
        let actions = first
            .effects
            .iter()
            .map(|effect| match effect {
                Action::RuntimeBuiltinTool {
                    effect_id, call, ..
                } => (
                    effect_id.clone(),
                    call.arguments["path"].as_str().unwrap().to_string(),
                ),
                effect => panic!("expected programmatic tool effect, got {effect:?}"),
            })
            .collect::<Vec<_>>();
        let image = |data: &str| ContentBlock::image(data, "image/png");
        let tool_result = |content: &str, image: ContentBlock| ToolResult::Success {
            content: vec![image],
            structured_content: StructuredContent::present(json!({"content": content})),
            meta: None,
        };

        // Do
        let second = advance_tool_result(
            first.state,
            actions[1].0.clone(),
            tool_result("second", image("c2Vjb25k")),
        );
        let completed = advance_tool_result(
            second.state,
            actions[0].0.clone(),
            tool_result("first", image("Zmlyc3Q=")),
        );

        // Assert
        assert_eq!(
            message_content(&completed.state.context.messages().last().unwrap().message),
            vec![
                ContentBlock::text(r#"{"first":"first","second":"second"}"#),
                ContentBlock::text(
                    "Additional content from `tools.file_system.read_file` (call 1):",
                ),
                image("Zmlyc3Q="),
                ContentBlock::text(
                    "Additional content from `tools.file_system.read_file` (call 2):",
                ),
                image("c2Vjb25k"),
            ]
        );
    }

    ///
    /// *Prepare*: A program returns an empty array.
    /// *Do*: Complete `run_typescript` without nested calls.
    /// *Assert*: The array remains an ordinary structured value with compact JSON content.
    ///
    #[test]
    fn empty_content_block_array_uses_ordinary_json_mode() {
        // Prepare / Do
        let completed = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({"code": "async function main() { return []; }"}),
            ),
        );

        // Assert
        let message = &completed.state.context.messages().last().unwrap().message;
        assert!(matches!(
            message,
            Message::Tool {
                outcome: ToolOutcome::Success,
                ..
            }
        ));
        assert_eq!(message_content(message), text_content("[]"));
    }

    #[test]
    fn invalid_content_block_array_uses_ordinary_json_mode() {
        let completed = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { return [{ type: 'image', data: 'missing-mime-type' }]; }"
                }),
            ),
        );

        let content = message_content(&completed.state.context.messages().last().unwrap().message);
        let [block] = content.as_slice() else {
            panic!("invalid block arrays should produce one JSON text block");
        };
        let Some(content) = block.block().as_text() else {
            panic!("invalid block arrays should produce one JSON text block");
        };
        assert_eq!(
            serde_json::from_str::<Value>(&content.text).unwrap(),
            json!([{"type": "image", "data": "missing-mime-type"}])
        );
    }

    #[test]
    fn authoritative_content_blocks_follow_program_logs() {
        let completed = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { console.log('selected'); return [{ type: 'image', data: 'aW1hZ2U=', mimeType: 'image/png' }]; }"
                }),
            ),
        );

        assert_eq!(
            message_content(&completed.state.context.messages().last().unwrap().message),
            vec![
                ContentBlock::text("stdout:\nselected".to_string()),
                ContentBlock::image("aW1hZ2U=", "image/png"),
            ]
        );
    }

    ///
    /// *Prepare*: A program authoritatively returns only blocks addressed to the user.
    /// *Do*: Project the successful result into assistant model context.
    /// *Assert*: The assistant receives empty content without a synthetic disclosure.
    ///
    #[test]
    fn user_only_authoritative_blocks_produce_empty_success_content() {
        // Prepare
        let code = "async function main() { return [{ type: 'image', data: 'dXNlcg==', mimeType: 'image/png', annotations: { audience: ['user'] }, _meta: { private: true } }]; }";

        // Do
        let completed = advance_llm(
            started(),
            assistant_tool("run_typescript", json!({"code": code})),
        );

        // Assert
        let message = &completed.state.context.messages().last().unwrap().message;
        assert!(matches!(
            message,
            Message::Tool {
                outcome: ToolOutcome::Success,
                meta: None,
                ..
            }
        ));
        assert!(message_content(message).is_empty());
    }

    ///
    /// *Prepare*: A nested tool explicitly returns `structuredContent: null` plus JSON text.
    /// *Do*: Return the nested value from the TypeScript program.
    /// *Assert*: The sandbox and outer result use the content fallback instead of JSON null.
    ///
    #[test]
    fn explicit_null_structured_content_falls_back_to_content_end_to_end() {
        // Prepare
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { return tools.file_system.read_file({ path: 'fallback.txt' }); }"
                }),
            ),
        );
        let action_id = awaiting_action_id(&first.state);
        let result = ToolResult::Success {
            content: text_content(r#"{"content":"fallback"}"#),
            structured_content: StructuredContent::present(Value::Null),
            meta: None,
        };

        // Do
        let completed = advance_tool_result(first.state, action_id, result);

        // Assert
        let message = &completed.state.context.messages().last().unwrap().message;
        assert_eq!(
            message_content(message),
            text_content(r#"{"content":"fallback"}"#)
        );
    }

    ///
    /// *Prepare*: A nested tool fails with text feedback and an image while the program leaves the
    /// rejection uncaught.
    /// *Do*: Resume the program with the failed tool result.
    /// *Assert*: The outer tool result is failed, names the program error, and retains only the
    /// provenance-labeled image from the nested result.
    ///
    #[test]
    fn uncaught_program_errors_are_failed_results_with_rich_context() {
        // Prepare
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { return tools.file_system.read_file({ path: 'missing.txt' }); }"
                }),
            ),
        );
        let action_id = awaiting_action_id(&first.state);
        let image = ContentBlock::image("ZXJyb3I=", "image/png");
        let result = ToolResult::Failure {
            content: vec![
                ContentBlock::text("verbose nested failure".to_string()),
                image.clone(),
            ],
            structured_content: StructuredContent::Absent,
            meta: None,
            error: ProtocolError {
                code: "not_found".to_string(),
                message: "file was not found".to_string(),
                retryable: false,
                details: Value::Null,
            },
        };

        // Do
        let completed = advance_tool_result(first.state, action_id, result);

        // Assert
        let message = &completed.state.context.messages().last().unwrap().message;
        assert!(matches!(
            message,
            Message::Tool {
                outcome: ToolOutcome::Failure,
                ..
            }
        ));
        let content = message_content(message);
        assert!(matches!(
            content[0].block(),
            rmcp::model::ContentBlock::Text(content)
                if content.text.starts_with("run_typescript failed: ")
                    && content.text.contains("file was not found")
        ));
        assert!(matches!(
            content[1].block(),
            rmcp::model::ContentBlock::Text(content)
                if content.text == "Calls, in order:\ntools.file_system.read_file 1: failed, check effects"
        ));
        assert!(matches!(
            content[2].block(),
            rmcp::model::ContentBlock::Text(content)
                if content.text == "Additional content from `tools.file_system.read_file` (call 1):"
        ));
        assert_eq!(content[3], image);
        assert!(!message_text(message).contains("verbose nested failure"));
    }

    ///
    /// *Prepare*: A program writes to stdout and stderr before returning structured data.
    /// *Do*: Complete the local `run_typescript` execution.
    /// *Assert*: The compact return value comes first, followed by labeled non-empty logs.
    ///
    #[test]
    fn program_logs_follow_the_compact_return_value() {
        // Prepare
        let code = "async function main() { console.log('hello'); console.error('warning'); return { ok: true }; }";

        // Do
        let completed = advance_llm(
            started(),
            assistant_tool("run_typescript", json!({"code": code})),
        );

        // Assert
        assert_eq!(
            message_content(&completed.state.context.messages().last().unwrap().message),
            vec![
                ContentBlock::text(r#"{"ok":true}"#.to_string()),
                ContentBlock::text("stdout:\nhello".to_string()),
                ContentBlock::text("stderr:\nwarning".to_string()),
            ]
        );
    }

    #[test]
    fn completed_typescript_execution_stays_inside_the_core() {
        let step = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({"code": "async function main() { return 42; }"}),
            ),
        );

        assert!(matches!(step.effect, Some(Action::Completion { .. })));
        assert!(message_text(step.state.context.messages().last().unwrap()).contains("42"));
    }

    #[test]
    fn empty_typescript_code_is_evaluated_by_the_sandbox() {
        let step = advance_llm(
            started(),
            assistant_tool("run_typescript", json!({"code": ""})),
        );

        assert!(matches!(step.effect, Some(Action::Completion { .. })));
        let message = step.state.context.messages().last().unwrap();
        assert_eq!(message_role(&message.message), Role::Tool);
        assert!(!message_text(message).contains("InvalidToolCall"));
        assert!(message_text(message).contains("must define async function main"));
    }

    #[test]
    fn programmatic_operation_ids_are_unique_across_turns() {
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({"code": "async function main() { return tools.file_system.read_file({ path: 'first.txt' }); }"}),
            ),
        );
        let (first_action_id, first_operation_id) = match first.effect {
            Some(Action::RuntimeBuiltinTool {
                effect_id,
                operation_id,
                ..
            }) => (effect_id, operation_id),
            effect => panic!("expected first programmatic tool effect, got {effect:?}"),
        };
        let completed_program = advance_tool(
            first.state,
            first_action_id,
            json!({"content": "first"}),
            None,
        );
        let completed_turn = advance_llm(completed_program.state, assistant_text("first answer"));
        let second_turn = advance(
            completed_turn.state,
            user_message("second turn", UserMessageMode::Queue),
        )
        .unwrap();
        let second = advance_llm(
            second_turn.state,
            assistant_tool(
                "run_typescript",
                json!({"code": "async function main() { return tools.file_system.read_file({ path: 'second.txt' }); }"}),
            ),
        );
        let Some(Action::RuntimeBuiltinTool {
            operation_id: second_operation_id,
            ..
        }) = second.effect
        else {
            panic!("expected second programmatic tool effect");
        };

        assert_ne!(first_operation_id, second_operation_id);
    }

    #[test]
    fn resumes_typescript_internally_between_external_tool_effects() {
        let first = advance_llm(
            started(),
            assistant_tool(
                "run_typescript",
                json!({
                    "code": "async function main() { const first = await tools.file_system.read_file({ path: 'first.txt' }); const second = await tools.file_system.read_file({ path: 'second.txt' }); return { first, second }; }"
                }),
            ),
        );
        let first_action_id = awaiting_action_id(&first.state);
        assert!(matches!(
            first.effect,
            Some(Action::RuntimeBuiltinTool { ref call, .. })
                if call.arguments["path"] == "first.txt"
        ));

        let second = advance_tool(
            first.state,
            first_action_id,
            json!({"content": "first"}),
            None,
        );
        let second_action_id = awaiting_action_id(&second.state);
        assert!(matches!(
            second.effect,
            Some(Action::RuntimeBuiltinTool { ref call, .. })
                if call.arguments["path"] == "second.txt"
        ));

        let completed = advance_tool(
            second.state,
            second_action_id,
            json!({"content": "second"}),
            None,
        );

        assert!(matches!(completed.effect, Some(Action::Completion { .. })));
        let content = message_text(completed.state.context.messages().last().unwrap());
        assert!(content.contains("first") && content.contains("second"));
    }
}
