use crate::core::error::CoreError;
use std::collections::BTreeSet;

use crate::core::config::OutputLimitRecovery;
use crate::core::features::compaction::{reply_context_usage, reported_context_tokens};
use crate::core::features::output_limit_recovery;
use crate::core::features::text_tool_call_recovery::{self, TextToolCall};
use crate::core::hooks::{CompletionHookOutput, HookContextUsage, HookPoint, PreLlmCallOutput};
use crate::core::state::HarnessState;
use crate::core::step_protocol::{DeterminismContext, TurnStopReason};
use crate::core::tools::context::ToolContext;
use crate::core::tools::execution::batch::{ToolBatchTransition, start_tool_batch};
use crate::core::wire::completion::{
    AgentCompletionAcceptance, CompletionCandidate, CompletionFinishReason, CompletionResult,
    CompletionResultPart, CompletionResultSemanticPart, TokenUsage, validate_token_usage,
};
use crate::core::wire::content::ContentBlock;
use crate::core::wire::content::content_blocks_to_text;
use crate::core::wire::content::validate_non_empty_content;
use crate::core::wire::message::{
    AssistantPart, AssistantRole, AssistantSemanticPart, CandidateMessage, Message, StoredMessage,
    ToolArguments, validate_assistant_parts,
};
use crate::core::wire::tool::ProtocolError;

use super::AgentCompletionPlan;
use crate::core::turn::lifecycle_hooks::{
    CompletionHookResolution, CompletionHookStage, PendingLifecycleHook,
};

pub(in crate::core::turn) struct CandidateContext<'a> {
    turn: CandidateTurn,
    hooks: CandidateHooks<'a>,
    tools: ToolContext<'a>,
    determinism: DeterminismContext,
}

impl<'a> CandidateContext<'a> {
    pub(in crate::core::turn) fn new(
        turn: CandidateTurn,
        hooks: CandidateHooks<'a>,
        tools: ToolContext<'a>,
        determinism: DeterminismContext,
    ) -> Self {
        Self {
            turn,
            hooks,
            tools,
            determinism,
        }
    }
}

pub(in crate::core::turn) struct CandidateTurn {
    iterations: u32,
    max_iterations: Option<u32>,
    output_limit_recovery: OutputLimitRecovery,
    output_limit_retries: u32,
    text_tool_call_retries: u32,
    /// The turn asks for an answer matching an output type, so its answer is
    /// JSON that may name a tool without calling it.
    structured_output: bool,
}

impl CandidateTurn {
    pub(in crate::core::turn) fn new(
        iterations: u32,
        max_iterations: Option<u32>,
        output_limit_recovery: OutputLimitRecovery,
        output_limit_retries: u32,
        text_tool_call_retries: u32,
        structured_output: bool,
    ) -> Self {
        Self {
            iterations,
            max_iterations,
            output_limit_recovery,
            output_limit_retries,
            text_tool_call_retries,
            structured_output,
        }
    }

    fn has_iteration_for_retry(&self) -> bool {
        let next_iteration = self.iterations + 1;
        !self
            .max_iterations
            .is_some_and(|max_iterations| next_iteration >= max_iterations)
    }
}

pub(in crate::core::turn) struct CandidateHooks<'a> {
    post_llm_binding_ids: Vec<String>,
    post_agent_binding_ids: Vec<String>,
    /// The state, before the reply joins its context, in which a hook reading the
    /// reply measures how full the context is.
    state: &'a HarnessState,
}

impl<'a> CandidateHooks<'a> {
    pub(in crate::core::turn) fn new(
        post_llm_binding_ids: Vec<String>,
        post_agent_binding_ids: Vec<String>,
        state: &'a HarnessState,
    ) -> Self {
        Self {
            post_llm_binding_ids,
            post_agent_binding_ids,
            state,
        }
    }
}

pub(in crate::core::turn) enum CompletionEvent {
    Succeeded {
        action_id: String,
        result: CompletionResult,
    },
    Failed {
        action_id: String,
        error: ProtocolError,
    },
    Hook(CompletionHookResolution),
}

pub(in crate::core::turn) struct CompletionTransition {
    pub(in crate::core::turn) resolution: CompletionResolution,
}

pub(in crate::core::turn) enum CompletionResolution {
    Wait(Box<CompletionWait>),
    Retry {
        action_id: String,
        next_iteration: u32,
        feedback: StoredMessage,
        /// The recovery budget the retry counts against.
        budget: RetryBudget,
    },
    Finish(CompletionFinish),
    Accept(Box<AcceptedCompletion>),
}

/// Why Core retries a completion, which decides the turn counter it spends.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(in crate::core::turn) enum RetryBudget {
    /// A Hook asked for the retry; no recovery budget applies.
    Hook,
    /// The completion reached the output token limit.
    OutputLimit,
    /// The completion held a tool call written as text.
    TextToolCall,
}

pub(in crate::core::turn) enum CompletionWait {
    Completion(AgentCompletionPlan),
    LifecycleHook(Box<PendingLifecycleHook>),
}

pub(in crate::core::turn) enum CompletionFinish {
    Skipped {
        action_id: String,
        reason: Vec<ContentBlock>,
    },
    Rejected {
        action_id: String,
        next_iteration: u32,
        reason: String,
    },
    Failed {
        action_id: String,
        error: ProtocolError,
    },
}

pub(in crate::core::turn) struct AcceptedCompletion {
    pub(in crate::core::turn) action_id: String,
    pub(in crate::core::turn) next_iteration: u32,
    /// Provider-reported context size (total tokens) for this completion,
    /// when the provider reported usage. Feeds the automatic compaction
    /// trigger so it reacts to the real context size, not only the estimate.
    pub(in crate::core::turn) context_tokens: Option<u64>,
    /// Provider-reported input size of the request, when reported. Measures
    /// the session's estimate correction.
    pub(in crate::core::turn) input_tokens: Option<u64>,
    /// Provider-reported usage, counted once the reply is committed.
    pub(in crate::core::turn) usage: Option<Box<TokenUsage>>,
    pub(in crate::core::turn) message: StoredMessage,
    pub(in crate::core::turn) candidate: CompletionCandidate,
    pub(in crate::core::turn) continuation: AcceptedCompletionContinuation,
}

pub(in crate::core::turn) enum AcceptedCompletionContinuation {
    /// `stop_reason`: `OutputLimit` when the model's reply stopped at the output limit and
    /// recovery did not retry it. It follows the model's finish reason, also when a hook replaced
    /// the reply's content.
    Complete {
        output: Vec<ContentBlock>,
        stop_reason: Option<TurnStopReason>,
    },
    ToolBatch(Box<ToolBatchTransition>),
}

pub(in crate::core::turn) fn resolve_completion(
    context: CandidateContext<'_>,
    event: CompletionEvent,
) -> Result<CompletionTransition, CoreError> {
    match event {
        CompletionEvent::Succeeded { action_id, result } => {
            let mut candidate = parse_completion_result(result)?;
            if recovers_from_output_limit(&context.turn, &candidate) {
                return Ok(CompletionTransition {
                    resolution: output_limit_retry(&context, action_id, &candidate),
                });
            }
            if let Some(found) = recovers_from_text_tool_call(&context, &candidate) {
                return Ok(CompletionTransition {
                    resolution: text_tool_call_retry(&context, action_id, &found),
                });
            }
            settle_cut_off_tool_calls(&mut candidate);
            let resolution = if context.hooks.post_llm_binding_ids.is_empty() {
                resolve_after_post_llm(&context, action_id, candidate, None)?
            } else {
                wait_for_hook(
                    &context,
                    action_id,
                    candidate,
                    None,
                    HookPoint::PostLlmCall,
                    context.hooks.post_llm_binding_ids.clone(),
                )?
            };
            Ok(CompletionTransition { resolution })
        }
        CompletionEvent::Failed { action_id, error } => Ok(CompletionTransition {
            resolution: CompletionResolution::Finish(CompletionFinish::Failed { action_id, error }),
        }),
        CompletionEvent::Hook(resolution) => Ok(CompletionTransition {
            resolution: resolve_completion_hook(&context, resolution)?,
        }),
    }
}

fn resolve_completion_hook(
    context: &CandidateContext<'_>,
    resolution: CompletionHookResolution,
) -> Result<CompletionResolution, CoreError> {
    match resolution {
        CompletionHookResolution::PreLlm {
            completion_action_id,
            output,
        } => match output {
            PreLlmCallOutput::Continue => Ok(CompletionResolution::Wait(Box::new(
                CompletionWait::Completion(AgentCompletionPlan::AwaitCompletion {
                    action_id: completion_action_id,
                }),
            ))),
            PreLlmCallOutput::Skip { reason } => {
                Ok(CompletionResolution::Finish(CompletionFinish::Skipped {
                    action_id: completion_action_id,
                    reason,
                }))
            }
        },
        CompletionHookResolution::Candidate {
            stage,
            completion_action_id,
            mut candidate,
            context: reading,
            output,
        } => match output {
            CompletionHookOutput::Accept { acceptance } => {
                apply_acceptance(&mut candidate, acceptance)?;
                match stage {
                    CompletionHookStage::PostLlm => resolve_after_post_llm(
                        context,
                        completion_action_id,
                        candidate,
                        Some(reading),
                    ),
                    CompletionHookStage::PostAgent => {
                        resolve_accepted(context, completion_action_id, candidate)
                    }
                }
            }
            CompletionHookOutput::Retry { feedback } => {
                resolve_retry(context, completion_action_id, feedback)
            }
            CompletionHookOutput::Reject { reason } => {
                resolve_rejection(context, completion_action_id, reason)
            }
        },
        CompletionHookResolution::Failed {
            completion_action_id,
            error,
        } => Ok(CompletionResolution::Finish(CompletionFinish::Failed {
            action_id: completion_action_id,
            error,
        })),
    }
}

/// Resolves `candidate` once the `post_llm_call` hooks accepted it, or without them.
/// `reading` is what those hooks read of the context, which a `post_agent_turn` hook
/// reads too: while the hook was pending nothing it is measured from could change, as
/// context waits for the next model call, a reconfiguration waits for no pending Action,
/// and an accepted replacement keeps the candidate's usage.
fn resolve_after_post_llm(
    context: &CandidateContext<'_>,
    action_id: String,
    candidate: CompletionCandidate,
    reading: Option<HookContextUsage>,
) -> Result<CompletionResolution, CoreError> {
    if candidate.message.tool_calls().is_empty() && !context.hooks.post_agent_binding_ids.is_empty()
    {
        return wait_for_hook(
            context,
            action_id,
            candidate,
            reading,
            HookPoint::PostAgentTurn,
            context.hooks.post_agent_binding_ids.clone(),
        );
    }
    resolve_accepted(context, action_id, candidate)
}

/// Waits for the hooks at `point` to read `candidate` and how full the context is
/// with it: `reading` when an earlier hook read it, or measured now, before the reply
/// joins the context.
fn wait_for_hook(
    context: &CandidateContext<'_>,
    action_id: String,
    candidate: CompletionCandidate,
    reading: Option<HookContextUsage>,
    point: HookPoint,
    hook_binding_ids: Vec<String>,
) -> Result<CompletionResolution, CoreError> {
    let usage = match reading {
        Some(usage) => usage,
        None => reply_context_usage(context.hooks.state, &candidate)?,
    };
    Ok(CompletionResolution::Wait(Box::new(
        CompletionWait::LifecycleHook(Box::new(PendingLifecycleHook::completion_candidate(
            action_id,
            candidate,
            usage,
            hook_binding_ids,
            point,
        )?)),
    )))
}

fn resolve_retry(
    context: &CandidateContext<'_>,
    action_id: String,
    feedback: Vec<ContentBlock>,
) -> Result<CompletionResolution, CoreError> {
    validate_non_empty_content(&feedback, "user message content")?;
    let feedback = StoredMessage::injected(Message::user(feedback));
    let next_iteration = context.turn.iterations + 1;
    if context
        .turn
        .max_iterations
        .is_some_and(|max_iterations| next_iteration >= max_iterations)
    {
        return Err(CoreError::invalid_command(
            "completion retry would exceed the maximum completion iterations",
        ));
    }
    Ok(CompletionResolution::Retry {
        action_id,
        next_iteration,
        feedback,
        budget: RetryBudget::Hook,
    })
}

/// A completion cut off at the output limit is unfinished: either an answer
/// that stops mid-sentence or a tool call whose arguments stop mid-value.
/// While the turn has recovery budget and an iteration to spend, discard it
/// before any Hook sees it and ask for a shorter response.
fn recovers_from_output_limit(turn: &CandidateTurn, candidate: &CompletionCandidate) -> bool {
    candidate.finish_reason == CompletionFinishReason::Length
        && turn
            .output_limit_recovery
            .allows_retry(turn.output_limit_retries)
        && turn.has_iteration_for_retry()
}

fn output_limit_retry(
    context: &CandidateContext<'_>,
    action_id: String,
    candidate: &CompletionCandidate,
) -> CompletionResolution {
    let output_tokens = candidate.usage.as_ref().map(|usage| usage.output_tokens);
    CompletionResolution::Retry {
        action_id,
        next_iteration: context.turn.iterations + 1,
        feedback: StoredMessage::injected(Message::user(output_limit_recovery::feedback(
            output_limit_recovery::CutOffAt::of(&candidate.message),
            output_tokens,
        ))),
        budget: RetryBudget::OutputLimit,
    }
}

/// A completion without tool calls whose text holds a tool call written as
/// text asked for a tool that never ran. While the turn has fewer than
/// `MAX_CONSECUTIVE_RETRIES` such discards in a row and an iteration to spend,
/// discard it before any Hook sees it and ask the model to call the tool again.
/// A completion cut off at the output limit is left to output-limit recovery,
/// and a turn with an output type answers in JSON, so neither is read.
fn recovers_from_text_tool_call(
    context: &CandidateContext<'_>,
    candidate: &CompletionCandidate,
) -> Option<TextToolCall> {
    if context.turn.text_tool_call_retries >= text_tool_call_recovery::MAX_CONSECUTIVE_RETRIES
        || !context.turn.has_iteration_for_retry()
        || context.turn.structured_output
        || candidate.finish_reason == CompletionFinishReason::Length
    {
        return None;
    }
    text_tool_call_recovery::find(&candidate.message, context.tools.model_tool_names())
}

fn text_tool_call_retry(
    context: &CandidateContext<'_>,
    action_id: String,
    found: &TextToolCall,
) -> CompletionResolution {
    CompletionResolution::Retry {
        action_id,
        next_iteration: context.turn.iterations + 1,
        feedback: StoredMessage::injected(Message::user(text_tool_call_recovery::feedback(found))),
        budget: RetryBudget::TextToolCall,
    }
}

/// Without recovery, a completion cut off inside a tool call keeps its tool
/// calls: each runs or reports its own argument error, as for any tool call
/// finish. Its finish reason becomes `tool_call` so the candidate stays a
/// well-formed tool call completion.
fn settle_cut_off_tool_calls(candidate: &mut CompletionCandidate) {
    if candidate.finish_reason == CompletionFinishReason::Length
        && !candidate.message.tool_calls().is_empty()
    {
        candidate.finish_reason = CompletionFinishReason::ToolCall;
    }
}

fn resolve_rejection(
    context: &CandidateContext<'_>,
    action_id: String,
    reason: Vec<ContentBlock>,
) -> Result<CompletionResolution, CoreError> {
    let reason = content_blocks_to_text(&reason, "completion rejection reason")?;
    Ok(CompletionResolution::Finish(CompletionFinish::Rejected {
        action_id,
        next_iteration: context.turn.iterations + 1,
        reason,
    }))
}

fn resolve_accepted(
    context: &CandidateContext<'_>,
    action_id: String,
    candidate: CompletionCandidate,
) -> Result<CompletionResolution, CoreError> {
    let next_iteration = context.turn.iterations + 1;
    if context
        .turn
        .max_iterations
        .is_some_and(|max_iterations| next_iteration > max_iterations)
    {
        return Err(CoreError::invalid_command(
            "maximum completion iterations exceeded",
        ));
    }
    let context_tokens = candidate.usage.as_ref().and_then(reported_context_tokens);
    let input_tokens = candidate.usage.as_ref().map(|usage| usage.input_tokens);
    let message = Message::assistant(candidate.message.content.clone());
    message.validate()?;
    let tool_calls = candidate.message.tool_calls();
    // The final iteration's tool call runs like any other. The turn stops after
    // the tool result lands, when the loop would otherwise start a completion it
    // has no budget for (see `apply_tool_batch_transition`), so the pending tool
    // is never stranded and the user is never left waiting on a silent turn.
    let continuation = if tool_calls.is_empty() {
        AcceptedCompletionContinuation::Complete {
            output: candidate.message.content_blocks(),
            stop_reason: (candidate.finish_reason == CompletionFinishReason::Length)
                .then_some(TurnStopReason::OutputLimit),
        }
    } else {
        AcceptedCompletionContinuation::ToolBatch(Box::new(start_tool_batch(
            context.tools,
            tool_calls,
            context.determinism,
        )?))
    };
    Ok(CompletionResolution::Accept(Box::new(AcceptedCompletion {
        action_id,
        next_iteration,
        context_tokens,
        input_tokens,
        usage: candidate.usage.clone().map(Box::new),
        message: StoredMessage::visible(message),
        candidate,
        continuation,
    })))
}

fn apply_acceptance(
    candidate: &mut CompletionCandidate,
    acceptance: AgentCompletionAcceptance,
) -> Result<(), CoreError> {
    if let AgentCompletionAcceptance::ReplaceAssistantContent { content } = acceptance {
        validate_non_empty_content(&content, "replacement assistant content")?;
        candidate.message.replace_content(content);
        // The next Hook or the commit receives the replaced candidate, so it
        // must already be a valid assistant message.
        validate_assistant_parts(&candidate.message.content)?;
    }
    Ok(())
}

pub(in crate::core::turn) fn parse_completion_result(
    result: CompletionResult,
) -> Result<CompletionCandidate, CoreError> {
    validate_token_usage(Some(&result.usage)).map_err(CoreError::invalid_command)?;
    if result.parts.is_empty() {
        return Err(CoreError::invalid_command(
            "completion result must contain at least one part",
        ));
    }

    let mut tool_call_ids = BTreeSet::new();
    let mut parts = Vec::with_capacity(result.parts.len());
    for part in result.parts {
        let part = match part {
            CompletionResultPart::Content(block) => AssistantPart::Content(block),
            CompletionResultPart::Semantic(CompletionResultSemanticPart::Reasoning {
                content,
                meta,
            }) => {
                if content.is_empty() {
                    return Err(CoreError::invalid_command(
                        "completion reasoning must contain at least one item",
                    ));
                }
                AssistantPart::Semantic(AssistantSemanticPart::Reasoning {
                    unknown: Default::default(),
                    content,
                    meta,
                })
            }
            CompletionResultPart::Semantic(CompletionResultSemanticPart::ToolCall {
                id,
                name,
                arguments_json,
                meta,
            }) => {
                if id.trim().is_empty() || name.trim().is_empty() {
                    return Err(CoreError::invalid_command(
                        "tool call IDs and names must not be empty",
                    ));
                }
                if !tool_call_ids.insert(id.clone()) {
                    return Err(CoreError::invalid_command(format!(
                        "duplicate tool call ID {id:?}"
                    )));
                }
                let arguments = match serde_json::from_str(&arguments_json) {
                    // Some providers stream a call to a tool without parameters
                    // as empty arguments. Store `{}` so the call runs and is
                    // replayed as valid JSON to any provider.
                    Err(_) if arguments_json.trim().is_empty() => ToolArguments::Json {
                        unknown: Default::default(),
                        raw: "{}".to_string(),
                        value: serde_json::json!({}),
                    },
                    Ok(value) => ToolArguments::Json {
                        unknown: Default::default(),
                        raw: arguments_json,
                        value,
                    },
                    Err(error) => ToolArguments::InvalidJson {
                        unknown: Default::default(),
                        raw: arguments_json,
                        error: error.to_string(),
                    },
                };
                AssistantPart::Semantic(AssistantSemanticPart::ToolCall {
                    unknown: Default::default(),
                    id,
                    name,
                    arguments,
                    meta,
                })
            }
        };
        parts.push(part);
    }

    let message = CandidateMessage {
        unknown: Default::default(),
        role: AssistantRole::Assistant,
        content: parts,
    };
    validate_assistant_parts(&message.content)?;
    let has_tool_call = !message.tool_calls().is_empty();
    match result.finish_reason {
        CompletionFinishReason::ToolCall if !has_tool_call => {
            return Err(CoreError::invalid_command(
                "tool_call finish requires at least one tool call",
            ));
        }
        CompletionFinishReason::ToolCall => {}
        // The output limit can stop a completion while it writes a tool call.
        CompletionFinishReason::Length => {}
        _ if has_tool_call => {
            return Err(CoreError::invalid_command(
                "only tool_call finish may contain a tool call",
            ));
        }
        _ => {}
    }

    Ok(CompletionCandidate {
        unknown: Default::default(),
        message,
        finish_reason: result.finish_reason,
        usage: Some(result.usage),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::testing::*;

    fn text_result(text: &str) -> CompletionResult {
        CompletionResult {
            parts: vec![CompletionResultPart::Content(ContentBlock::text(text))],
            finish_reason: CompletionFinishReason::Stop,
            usage: test_usage(),
        }
    }

    #[test]
    fn completion_retry_appends_feedback_without_storing_the_rejected_draft() {
        let step = advance_llm_retry(started(), "add evidence").unwrap();

        let Some(Action::Completion {
            iteration,
            model_input:
                ModelInputUpdate {
                    messages: ModelMessageUpdate::Replace { messages, .. },
                    ..
                },
            ..
        }) = step.effect
        else {
            panic!("expected a completion effect");
        };
        assert_eq!(iteration, 1);
        assert_eq!(iterations(&step.state), 1);
        assert_eq!(
            messages,
            step.state
                .context
                .messages()
                .iter()
                .map(|stored| stored.message.clone())
                .collect::<Vec<_>>()
        );
        assert_eq!(message_role(messages.last().unwrap()), Role::User);
        assert_eq!(message_text(messages.last().unwrap()), "add evidence");
        assert!(
            !messages
                .iter()
                .any(|message| message_text(message) == "rejected draft")
        );
    }

    #[test]
    fn completion_rejection_stores_only_the_rejection_state() {
        let mut state = started();
        edit_config(&mut state, |config| {
            add_always_hook(config, HookPoint::PostLlmCall)
        });
        let messages = state.context.messages().to_vec();
        let action_id = awaiting_action_id(&state);
        let state = advance(
            state,
            HarnessCommand::CompletionSucceeded {
                action_id: action_id.clone(),
                result: text_result("draft"),
            },
        )
        .unwrap()
        .state;
        let hook_action_id = awaiting_action_id(&state);
        let step = advance(
            state,
            HarnessCommand::HookCompleted {
                action_id: hook_action_id,
                result: HookResult::PostLlmCall(CompletionHookOutput::Reject {
                    reason: vec![ContentBlock::text("unsafe")],
                }),
            },
        )
        .unwrap();

        assert_eq!(step.effect, None);
        assert_eq!(step.effects, Vec::new());
        // The rejected draft is not committed: context is untouched, and the turn
        // ends carrying only why it declined.
        assert_eq!(step.state.context.messages(), messages);
        assert_eq!(step.output(), Some(vec![ContentBlock::text("unsafe")]));
        assert_eq!(
            turn_outcome(&step.state),
            Some(&TurnOutcome::Rejected {
                unknown: Default::default(),
                reason: "unsafe".to_string()
            })
        );
    }

    #[test]
    fn completion_retry_rejects_the_final_iteration_transactionally() {
        let mut config = config();
        config.settings.turn.max_iterations = Some(1);
        let mut state = started_with(config);
        edit_config(&mut state, |config| {
            add_always_hook(config, HookPoint::PostLlmCall)
        });
        let action_id = awaiting_action_id(&state);
        state = advance(
            state,
            HarnessCommand::CompletionSucceeded {
                action_id: action_id.clone(),
                result: text_result("draft"),
            },
        )
        .unwrap()
        .state;
        let before = state.clone();
        let hook_action_id = awaiting_action_id(&state);
        let error = advance_in_place(
            &mut state,
            HarnessCommand::HookCompleted {
                action_id: hook_action_id,
                result: HookResult::PostLlmCall(CompletionHookOutput::Retry {
                    feedback: vec![ContentBlock::text("try again".to_string())],
                }),
            },
            test_determinism(),
        )
        .unwrap_err();

        assert_eq!(
            error.detail(),
            "completion retry would exceed the maximum completion iterations"
        );
        assert_eq!(state, before);
    }

    #[test]
    fn final_iteration_tool_call_dispatches_the_tool() {
        let mut config = config();
        config.settings.turn.max_iterations = Some(1);
        let state = advance(
            initial_state(config).unwrap(),
            user_message("work", UserMessageMode::Queue),
        )
        .unwrap()
        .state;

        let step = advance_llm(
            state,
            assistant_tool("read_file", json!({"path": "notes.txt"})),
        );

        // The final iteration's tool call runs like any other rather than being
        // rejected: the turn is still active with a tool Action to dispatch.
        assert!(step.effect.is_some());
        assert_eq!(turn_outcome(&step.state), None);
        assert_eq!(iterations(&step.state), 1);
        assert_eq!(
            message_role(&step.state.context.messages().last().unwrap().message),
            Role::Assistant
        );
    }

    #[test]
    fn exceeded_iteration_limit_completes_with_rejection() {
        let mut config = config();
        config.settings.turn.max_iterations = Some(1);
        let mut state = started_with(config);
        state.require_active_mut().unwrap().iterations = 1;

        let before = state.clone();
        let action_id = awaiting_action_id(&state);
        let error = advance(
            state,
            HarnessCommand::CompletionSucceeded {
                action_id,
                result: text_result("too late"),
            },
        )
        .unwrap_err();

        assert_eq!(error.detail(), "maximum completion iterations exceeded");
        assert_eq!(iterations(&before), 1);
    }
}
