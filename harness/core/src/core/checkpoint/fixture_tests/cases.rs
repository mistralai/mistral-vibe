use std::collections::BTreeSet;

use serde_json::{Value, json};

use super::{CONFIG_SECRET, FixtureCase};
use crate::core::features::compaction::{
    CompactionBudgets, CompactionProjection, CompactionProjectionFit, CompactionTrigger,
    PartialSummary, PendingCompaction,
};
use crate::core::features::programmatic_tool_calling::{
    PendingProgramOperation, ProgramExecution, ProgramOperation, ProgramOperationRecord,
    ToolFunction,
};
use crate::core::features::repeated_tool_failure::{FailingCalls, ProgramCalls, ProgramFailure};
use crate::core::features::skills;
use crate::core::features::usage::CommittedTokenUsage;
use crate::core::hooks::{HookContextMessage, hook_action_id};
use crate::core::pending_input::{PendingEntry, PendingInput};
use crate::core::tools::execution::external_call::{ExternalCallStage, PendingExternalCall};
use crate::core::tools::external::RuntimeBuiltinToolName;
use crate::core::wire::user_message::{OutputType, TurnInputKind};
use crate::core::{
    ActivePhase, ActiveTurn, AssistantPart, AssistantRole, AssistantSemanticPart, CandidateMessage,
    CompletionCandidate, CompletionFinishReason, CompletionPurpose, ContentBlock, ExternalTool,
    ExternalToolCall, HarnessConfig, HarnessState, HookPoint, Message, Notification,
    NotificationLevel, NotificationSource, PendingLifecycleHook, ProcessTerminalStatus,
    ProtocolError, SkillDefinition, StoredMessage, StructuredContent, TokenUsage, ToolArguments,
    ToolBatch, ToolCall, ToolExecution, ToolExecutionState, ToolOrigin, ToolResult, TurnOutcome,
    TurnState,
};

pub(super) fn fixture_cases() -> Vec<FixtureCase> {
    let cases = vec![
        FixtureCase {
            file_name: "idle-empty.json",
            state: empty_state(),
        },
        FixtureCase {
            file_name: "idle-history-notifications.json",
            state: idle_history_notifications_state(),
        },
        FixtureCase {
            file_name: "idle-history-source-image.json",
            state: source_image_state(),
        },
        FixtureCase {
            file_name: "active-awaiting-agent-completion.json",
            state: awaiting_completion_state(CompletionPurpose::Agent),
        },
        FixtureCase {
            file_name: "active-awaiting-agent-completion-output-type.json",
            state: awaiting_typed_completion_state(),
        },
        FixtureCase {
            file_name: "active-awaiting-compaction-completion.json",
            state: awaiting_completion_state(CompletionPurpose::Compaction),
        },
        FixtureCase {
            file_name: "active-awaiting-compaction-in-context.json",
            state: awaiting_compaction_state(CompactionFixturePhase::InContext),
        },
        FixtureCase {
            file_name: "active-awaiting-compaction-cut-off-retry.json",
            state: awaiting_compaction_state(CompactionFixturePhase::CutOffRetry),
        },
        FixtureCase {
            file_name: "between-turn-manual-compaction.json",
            state: between_turn_manual_compaction_state(),
        },
        FixtureCase {
            file_name: "active-hook-pre-agent.json",
            state: pre_agent_hook_state(
                vec![text_block("start work")],
                TurnInputKind::User,
                Vec::new(),
                Vec::new(),
            ),
        },
        FixtureCase {
            file_name: "active-hook-pre-agent-empty-context.json",
            state: pre_agent_hook_state(
                Vec::new(),
                TurnInputKind::Context,
                Vec::new(),
                vec![HookContextMessage {
                    unknown: Default::default(),
                    content: vec![text_block("Agent result from /root/worker: done")],
                }],
            ),
        },
        FixtureCase {
            file_name: "active-hook-pre-agent-context.json",
            state: pre_agent_hook_state(
                Vec::new(),
                TurnInputKind::Context,
                vec![text_block("CI log: 3 failures")],
                Vec::new(),
            ),
        },
        FixtureCase {
            file_name: "active-user-turn-delivered-steering.json",
            state: user_turn_delivered_steering_state(),
        },
        FixtureCase {
            file_name: "active-context-turn-input.json",
            state: context_turn_input_state(),
        },
        FixtureCase {
            file_name: "active-hook-pre-llm.json",
            state: completion_hook_state(HookPoint::PreLlmCall),
        },
        FixtureCase {
            file_name: "active-hook-post-llm.json",
            state: completion_hook_state(HookPoint::PostLlmCall),
        },
        FixtureCase {
            file_name: "active-hook-post-agent.json",
            state: completion_hook_state(HookPoint::PostAgentTurn),
        },
        FixtureCase {
            file_name: "active-tool-batch.json",
            state: tool_batch_state(),
        },
        FixtureCase {
            file_name: "active-skill-read.json",
            state: skill_read_state(),
        },
        terminal_case(
            "terminal-completed.json",
            TurnOutcome::Completed {
                unknown: Default::default(),
                output: vec![ContentBlock::image("aW1hZ2U=", "image/png")],
            },
        ),
        terminal_case(
            "terminal-rejected.json",
            TurnOutcome::Rejected {
                unknown: Default::default(),
                reason: "policy rejected the completion".to_string(),
            },
        ),
        terminal_case(
            "terminal-failed.json",
            TurnOutcome::Failed {
                error_unknown: Default::default(),
                unknown: Default::default(),
                error: protocol_error("provider_failed", "provider request failed"),
            },
        ),
        terminal_case(
            "terminal-interrupted.json",
            TurnOutcome::Interrupted {
                unknown: Default::default(),
                reason: Some("user stopped the turn".to_string()),
            },
        ),
        terminal_case(
            "terminal-interrupted-without-reason.json",
            TurnOutcome::Interrupted {
                unknown: Default::default(),
                reason: None,
            },
        ),
    ];
    cases
        .into_iter()
        .map(|mut case| {
            align_synthetic_turn_context(&mut case.state);
            case
        })
        .collect()
}

/// Aligns synthetic fixture context bookkeeping with live Core state: a committed active or
/// terminal Turn has already consumed waiting context, and a running user Turn records its input.
fn align_synthetic_turn_context(state: &mut HarnessState) {
    let committed_or_terminal = match &state.turn {
        TurnState::Active(active) => !active.is_awaiting_pre_agent_hook(),
        TurnState::Terminal { .. } => true,
        TurnState::Idle { .. } | TurnState::PostCompaction(_) | TurnState::Compacting { .. } => {
            false
        }
    };
    if committed_or_terminal {
        state
            .context
            .restore_waiting_context(0)
            .expect("clearing waiting context always succeeds");
    }
    if state.context.turn_input().is_some() {
        return;
    }
    let Some(active) = state.active() else {
        return;
    };
    if active.is_awaiting_pre_agent_hook() || active.input_reduced {
        return;
    }
    let input = state.context.legacy_turn_input(active.delivered_steering);
    state
        .context
        .restore_turn_input(input)
        .expect("a user's Turn input is a user message");
}

fn fixture_config() -> HarnessConfig {
    let mut config = crate::core::testing::config();
    config.task_id = "checkpoint-fixture-task".to_string();
    config.system_instructions = CONFIG_SECRET.to_string();
    config
}

fn empty_state() -> HarnessState {
    crate::core::initial_state(fixture_config()).unwrap()
}

fn historical_state() -> HarnessState {
    let mut state = crate::core::initial_state_with_history(
        fixture_config(),
        vec![
            Message::system_text("historical system message"),
            Message::user_text("historical user message"),
        ],
    )
    .unwrap();
    state
        .context
        .push_before_next_turn(StoredMessage::injected(Message::user_text(
            "runtime-injected context",
        )))
        .unwrap();
    state.compaction_count = 2;
    state
}

/// History whose user message holds a source image: an MCP image with empty
/// data and its source key, which a Core that does not know the key restores
/// as an ordinary image.
fn source_image_state() -> HarnessState {
    let content = serde_json::from_value(json!([
        {"type": "text", "text": "describe this"},
        {
            "type": "image",
            "data": "",
            "mimeType": "image/png",
            "_meta": {"ai.mistral.agents/source": {"version": 1, "type": "uri", "uri": "upload://agents/picture"}},
        },
    ]))
    .unwrap();
    crate::core::initial_state_with_history(
        fixture_config(),
        vec![
            Message::user(content),
            Message::assistant(vec![AssistantPart::Content(ContentBlock::text(
                "a picture",
            ))]),
        ],
    )
    .unwrap()
}

fn idle_history_notifications_state() -> HarnessState {
    let mut state = historical_state();
    let pending = Notification {
        unknown: Default::default(),
        id: "notification-pending".to_string(),
        source: NotificationSource::BackgroundProcess {
            unknown: Default::default(),
            process_id: "process-1".to_string(),
            status: ProcessTerminalStatus::Completed,
            exit_code: Some(0),
        },
        level: NotificationLevel::Info,
        message: "background process completed".to_string(),
        content: vec![text_block("notification attachment")],
    };
    state.pending_input = PendingInput::try_from_parts(
        vec![PendingEntry::Notification(pending).into()],
        vec!["notification-received".to_string().into()],
    )
    .unwrap();
    state
}

/// The summary request a compaction fixture has out.
#[derive(Clone, Copy)]
enum CompactionFixturePhase {
    InContext,
    Standalone,
    CutOffRetry,
}

fn awaiting_completion_state(purpose: CompletionPurpose) -> HarnessState {
    match purpose {
        CompletionPurpose::Agent => awaiting_state(None),
        CompletionPurpose::Compaction => {
            awaiting_compaction_state(CompactionFixturePhase::Standalone)
        }
    }
}

fn awaiting_typed_completion_state() -> HarnessState {
    let mut state = awaiting_state(None);
    state
        .active_mut()
        .expect("the awaiting state has an active turn")
        .output_type = Some(OutputType {
        name: "City".to_string(),
        schema: json!({
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        }),
    });
    state
}

fn awaiting_compaction_state(phase: CompactionFixturePhase) -> HarnessState {
    awaiting_state(Some(phase))
}

fn awaiting_state(compaction: Option<CompactionFixturePhase>) -> HarnessState {
    let mut state = historical_state();
    let turn_id = "turn-active".to_string();
    let iterations = 3;
    let compaction_projection = compaction.map(|phase| {
        state
            .context
            .push_in_current_turn(StoredMessage::visible(Message::assistant(vec![
                AssistantPart::Content(text_block("completed projected round")),
            ])));
        state
            .context
            .push_in_current_turn(StoredMessage::visible(Message::user_text(
                "current raw request",
            )));
        let in_context = fixture_projection(&state, "");
        let tools = state.resolved_tools().top_level_tools();
        let budget = fixture_budgets(&state).request;
        let prompts = &state.config().settings.prompts.compaction;
        match phase {
            CompactionFixturePhase::InContext => in_context,
            CompactionFixturePhase::Standalone => in_context
                .after_failure(tools, budget, prompts)
                .expect("fixture standalone request is valid")
                .expect("an in-context request falls back to standalone"),
            // The in-context summary was cut off after its first words.
            CompactionFixturePhase::CutOffRetry => in_context
                .after_cut_off(
                    PartialSummary::new(
                        Some("The user asked to rename the config".to_string()),
                        Some(TokenUsage {
                            unknown: Default::default(),
                            input_tokens: 1_200,
                            output_tokens: 300,
                            total_tokens: 1_500,
                            cached_input_tokens: 0,
                            cache_write_tokens: 0,
                            reasoning_tokens: 0,
                        }),
                    ),
                    tools,
                    budget,
                    prompts,
                )
                .expect("fixture cut-off retry is valid")
                .expect("a first cut-off summary is asked for again"),
        }
    });
    let phase = match compaction_projection {
        None => ActivePhase::AwaitingCompletion {
            unknown: Default::default(),
            action_id: crate::core::action_id::completion("checkpoint-fixture-task", 2, 3),
        },
        Some(projection) => ActivePhase::AwaitingCompaction {
            unknown: Default::default(),
            pending: PendingCompaction::in_turn(
                crate::core::action_id::compaction("checkpoint-fixture-task", 3),
                turn_id.clone(),
                iterations,
                projection,
            ),
        },
    };
    state.turn = TurnState::Active(ActiveTurn {
        queued_unknown: Default::default(),
        unknown: Default::default(),
        turn_id,
        iterations,
        phase,
        pending_context: Vec::new(),
        model_input_ready: false,
        output_limit_retries: 0,
        text_tool_call_retries: 0,
        output_type: None,
        output_type_unknown: Default::default(),
        delivered_steering: 0,
        input_reduced: false,
        program_calls: Vec::new(),
        connector_guidance_shown: BTreeSet::new(),
    });
    // An earlier reply measured the estimate as short by a quarter.
    state.estimate_correction =
        crate::core::features::compaction::EstimateCorrection::restore(1.25)
            .expect("fixture estimate correction is valid");
    state.last_reported_context_tokens = Some(41_000);
    state.committed_token_usage = Some(
        CommittedTokenUsage {
            input_tokens: 96_000,
            output_tokens: 4_500,
            cached_input_tokens: 64_000,
        }
        .into(),
    );
    state.turn_token_usage = Some(
        CommittedTokenUsage {
            input_tokens: 41_000,
            output_tokens: 1_500,
            cached_input_tokens: 32_000,
        }
        .into(),
    );
    state
}

fn between_turn_manual_compaction_state() -> HarnessState {
    let mut state = historical_state();
    let projection = fixture_projection(&state, "preserve fixture details");
    state.turn = TurnState::Compacting {
        unknown: Default::default(),
        pending: PendingCompaction::between_turns(
            crate::core::action_id::compaction("checkpoint-fixture-task", 3),
            CompactionTrigger::Manual,
            projection,
        ),
    };
    state
}

/// A Turn waiting on its pre-agent hook. A `context` Turn has no user content; its own context
/// may be empty, when what waits for it, which the hook reads, is its only input.
fn pre_agent_hook_state(
    user_content: Vec<ContentBlock>,
    input_kind: TurnInputKind,
    context_input: Vec<ContentBlock>,
    context_messages: Vec<HookContextMessage>,
) -> HarnessState {
    let mut state = empty_state();
    let turn_id = "turn-pre-agent".to_string();
    state.turn = TurnState::Active(ActiveTurn {
        queued_unknown: Default::default(),
        unknown: Default::default(),
        turn_id: turn_id.clone(),
        iterations: 0,
        phase: ActivePhase::AwaitingHook {
            unknown: Default::default(),
            pending: PendingLifecycleHook::PreAgentTurn {
                unknown: Default::default(),
                action_id: hook_action_id(&turn_id, HookPoint::PreAgentTurn),
                hook_binding_ids: vec!["hook-pre-agent".to_string()],
                turn_id,
                user_content,
                input_kind,
                context_input,
                context_messages,
            },
        },
        pending_context: Vec::new(),
        model_input_ready: false,
        output_limit_retries: 0,
        text_tool_call_retries: 0,
        output_type: None,
        output_type_unknown: Default::default(),
        delivered_steering: 0,
        input_reduced: false,
        program_calls: Vec::new(),
        connector_guidance_shown: BTreeSet::new(),
    });
    state
}

/// A user's Turn waiting on its model reply, with one steering message delivered after its own
/// message. Its checkpoint writes `delivered_steering` and no `context.turn_input`, since the
/// steering count finds the input.
fn user_turn_delivered_steering_state() -> HarnessState {
    let mut state = historical_state();
    state
        .context
        .extend_new_turn(
            "turn-user-steered",
            Vec::new(),
            Some(StoredMessage::visible(Message::user_text("fix the build"))),
        )
        .expect("the fixture Turn starts");
    state
        .context
        .push_in_current_turn(StoredMessage::visible(Message::user_text(
            "also run the tests",
        )));
    state.turn = TurnState::Active(committed_turn("turn-user-steered", 1));
    state
}

/// A Turn a context input started, waiting on its model reply. The steering count cannot find
/// an injected input, so the checkpoint records `context.turn_input`.
fn context_turn_input_state() -> HarnessState {
    let mut state = historical_state();
    state
        .context
        .extend_new_turn(
            "turn-context-input",
            Vec::new(),
            Some(StoredMessage::injected(Message::context(vec![text_block(
                "the deploy finished",
            )]))),
        )
        .expect("the fixture Turn starts");
    state.turn = TurnState::Active(committed_turn("turn-context-input", 0));
    state
}

/// A running Turn that committed its input and waits on its model reply.
fn committed_turn(turn_id: &str, delivered_steering: u32) -> ActiveTurn {
    ActiveTurn {
        queued_unknown: Default::default(),
        unknown: Default::default(),
        turn_id: turn_id.to_string(),
        iterations: 1,
        phase: ActivePhase::AwaitingCompletion {
            unknown: Default::default(),
            action_id: crate::core::action_id::completion("checkpoint-fixture-task", 2, 5),
        },
        pending_context: Vec::new(),
        model_input_ready: false,
        output_limit_retries: 0,
        text_tool_call_retries: 0,
        output_type: None,
        output_type_unknown: Default::default(),
        delivered_steering,
        input_reduced: false,
        program_calls: Vec::new(),
        connector_guidance_shown: BTreeSet::new(),
    }
}

fn completion_hook_state(point: HookPoint) -> HarnessState {
    let mut state = historical_state();
    let completion_action_id = crate::core::action_id::completion("checkpoint-fixture-task", 2, 3);
    let action_id = hook_action_id(&completion_action_id, point);
    let hook_binding_ids = vec![format!("hook-{point:?}")];
    let candidate = completion_candidate();
    let context = crate::core::features::compaction::reply_context_usage(&state, &candidate)
        .expect("the fixture context measures");
    let pending = match point {
        HookPoint::PreLlmCall => PendingLifecycleHook::PreLlmCall {
            unknown: Default::default(),
            action_id,
            hook_binding_ids,
            completion_action_id,
        },
        HookPoint::PostLlmCall => PendingLifecycleHook::PostLlmCall {
            unknown: Default::default(),
            action_id,
            hook_binding_ids,
            completion_action_id,
            candidate: candidate.clone(),
            context: context.clone(),
        },
        HookPoint::PostAgentTurn => PendingLifecycleHook::PostAgentTurn {
            unknown: Default::default(),
            action_id,
            hook_binding_ids,
            completion_action_id,
            candidate: candidate.clone(),
            context: context.clone(),
        },
        point => panic!("unsupported completion-hook fixture point: {point:?}"),
    };
    state.turn = TurnState::Active(ActiveTurn {
        queued_unknown: Default::default(),
        unknown: Default::default(),
        turn_id: "turn-hook".to_string(),
        iterations: 2,
        phase: ActivePhase::AwaitingHook {
            unknown: Default::default(),
            pending,
        },
        pending_context: Vec::new(),
        model_input_ready: false,
        output_limit_retries: 0,
        text_tool_call_retries: 0,
        output_type: None,
        output_type_unknown: Default::default(),
        delivered_steering: 0,
        input_reduced: false,
        program_calls: Vec::new(),
        connector_guidance_shown: BTreeSet::new(),
    });
    state
}

fn completion_candidate() -> CompletionCandidate {
    CompletionCandidate {
        unknown: Default::default(),
        message: CandidateMessage {
            unknown: Default::default(),
            role: AssistantRole::Assistant,
            content: vec![AssistantPart::Content(text_block("candidate answer"))],
        },
        finish_reason: CompletionFinishReason::Stop,
        usage: Some(TokenUsage {
            unknown: Default::default(),
            input_tokens: 10,
            output_tokens: 4,
            total_tokens: 14,
            cached_input_tokens: 3,
            cache_write_tokens: 2,
            reasoning_tokens: 1,
        }),
    }
}

fn tool_batch_state() -> HarnessState {
    let mut state = historical_state();
    let assistant_message_count = state.context.message_count() + 1;
    let executions = vec![
        direct_pre_hook_execution(),
        direct_pending_execution(),
        direct_post_hook_execution(),
        completed_execution(),
        completed_failure_execution(),
        program_execution(assistant_message_count),
    ];
    state
        .context
        .push_in_current_turn(StoredMessage::visible(tool_batch_assistant_message(
            &executions,
        )));
    state.turn = TurnState::Active(ActiveTurn {
        queued_unknown: Default::default(),
        unknown: Default::default(),
        turn_id: "turn-tools".to_string(),
        iterations: 4,
        phase: ActivePhase::AwaitingToolBatch {
            unknown: Default::default(),
            batch: ToolBatch {
                unknown: Default::default(),
                executions,
            },
        },
        pending_context: Vec::new(),
        model_input_ready: false,
        output_limit_retries: 0,
        text_tool_call_retries: 0,
        output_type: None,
        output_type_unknown: Default::default(),
        delivered_steering: 0,
        input_reduced: false,
        program_calls: vec![ProgramCalls {
            call_id: "program-earlier".to_string(),
            failing: FailingCalls {
                failure: ProgramFailure {
                    tool: "file_system.read_file".to_string(),
                    arguments: json!({"path": "notes.txt"}),
                    error: json!({"code": "file_not_found", "message": "notes.txt: no such file"}),
                    content: vec![ContentBlock::text("notes.txt: no such file")],
                    unknown: Default::default(),
                },
                count: 2,
                every_call: true,
                unknown: Default::default(),
            },
            stopped: true,
            unknown: Default::default(),
        }],
        connector_guidance_shown: BTreeSet::from(["github".to_string()]),
    });
    state.pending_input = PendingInput::try_from_parts(
        vec![
            PendingEntry::Steering(StoredMessage::visible(Message::user_text(
                "steer after the current batch",
            )))
            .into(),
            PendingEntry::Notification(Notification {
                unknown: Default::default(),
                id: "notification-after-steering".to_string(),
                source: NotificationSource::BackgroundProcess {
                    unknown: Default::default(),
                    process_id: "process-2".to_string(),
                    status: ProcessTerminalStatus::Completed,
                    exit_code: Some(0),
                },
                level: NotificationLevel::Info,
                message: "background process completed".to_string(),
                content: Vec::new(),
            })
            .into(),
        ],
        Vec::new(),
    )
    .unwrap();
    state
}

fn skill_read_state() -> HarnessState {
    let mut config = fixture_config();
    config.capabilities.skills.push(SkillDefinition {
        name: "zeta-review".to_string(),
        description: "Review fixture state.".to_string(),
        path: "/skills/zeta/SKILL.md".to_string(),
    });
    let mut state = crate::core::initial_state_with_history(
        config,
        vec![Message::user_text("load the review skill")],
    )
    .unwrap();
    let execution = direct_skill_pending_execution();
    state
        .context
        .push_in_current_turn(StoredMessage::visible(tool_batch_assistant_message(
            std::slice::from_ref(&execution),
        )));
    state.turn = TurnState::Active(ActiveTurn {
        queued_unknown: Default::default(),
        unknown: Default::default(),
        turn_id: "turn-skill-read".to_string(),
        iterations: 1,
        phase: ActivePhase::AwaitingToolBatch {
            unknown: Default::default(),
            batch: ToolBatch {
                unknown: Default::default(),
                executions: vec![execution],
            },
        },
        pending_context: Vec::new(),
        model_input_ready: false,
        output_limit_retries: 0,
        text_tool_call_retries: 0,
        output_type: None,
        output_type_unknown: Default::default(),
        delivered_steering: 0,
        input_reduced: false,
        program_calls: Vec::new(),
        connector_guidance_shown: BTreeSet::new(),
    });
    state
}

fn fixture_budgets(state: &HarnessState) -> CompactionBudgets {
    CompactionBudgets::from_settings(&state.config().settings.context, state.estimate_correction)
}

fn fixture_projection(state: &HarnessState, extra_instructions: &str) -> CompactionProjection {
    let projection = CompactionProjection::initial(
        state.context.messages(),
        state.generated_system_message(),
        extra_instructions,
        state.resolved_tools().top_level_tools(),
        fixture_budgets(state).request,
        &state.config().settings.prompts.compaction,
    )
    .expect("fixture compaction projection can be estimated");
    let CompactionProjectionFit::Fitted(projection) = projection else {
        panic!("fixture compaction projection is valid");
    };
    projection
}

fn tool_batch_assistant_message(executions: &[ToolExecution]) -> Message {
    Message::assistant(
        executions
            .iter()
            .map(|execution| {
                AssistantPart::Semantic(AssistantSemanticPart::ToolCall {
                    unknown: Default::default(),
                    id: execution.call.id.clone(),
                    name: execution.call.name.clone(),
                    arguments: ToolArguments::Json {
                        unknown: Default::default(),
                        raw: serde_json::to_string(&execution.call.arguments).unwrap(),
                        value: execution.call.arguments.clone(),
                    },
                    meta: None,
                })
            })
            .collect(),
    )
}

fn direct_pre_hook_execution() -> ToolExecution {
    let call_id = "direct-pre";
    let call = external_read_call(call_id, ToolOrigin::TopLevel, "pre.txt");
    ToolExecution {
        call: model_tool_call(call_id, "read_file", json!({ "path": "pre.txt" })),
        state: ToolExecutionState::Direct(PendingExternalCall::awaiting_pre_hook(
            call,
            vec!["hook-direct-pre".to_string()],
        )),
    }
}

fn direct_pending_execution() -> ToolExecution {
    let call_id = "direct-pending";
    ToolExecution {
        call: model_tool_call(call_id, "read_file", json!({ "path": "pending.txt" })),
        state: ToolExecutionState::Direct(PendingExternalCall::pending(
            external_read_call(call_id, ToolOrigin::TopLevel, "pending.txt"),
            None,
        )),
    }
}

fn direct_skill_pending_execution() -> ToolExecution {
    let call_id = "direct-skill";
    let arguments = json!({ "name": "zeta-review" });
    ToolExecution {
        call: model_tool_call(call_id, "skill", arguments.clone()),
        state: ToolExecutionState::Direct(PendingExternalCall::pending(
            ExternalToolCall {
                action_id: crate::core::tools::external::effect_id_for_operation(
                    ToolOrigin::TopLevel,
                    call_id,
                ),
                call_id: call_id.to_string(),
                origin: ToolOrigin::TopLevel,
                call: ExternalTool::RuntimeBuiltin {
                    name: skills::ToolName::Read.runtime_tool(),
                    invocation_name: "skill".to_string(),
                    arguments,
                },
            },
            None,
        )),
    }
}

fn direct_post_hook_execution() -> ToolExecution {
    let call_id = "direct-post";
    let call = external_read_call(call_id, ToolOrigin::TopLevel, "post.txt");
    ToolExecution {
        call: model_tool_call(call_id, "read_file", json!({ "path": "post.txt" })),
        state: ToolExecutionState::Direct(PendingExternalCall {
            stage: ExternalCallStage::AwaitingPostHook {
                hook_action_id: hook_action_id(&call.action_id, HookPoint::PostToolCall),
                hook_binding_ids: vec!["hook-direct-post".to_string()],
                result: successful_tool_result("raw direct result"),
                duration_ms: None,
                unknown: Default::default(),
                result_unknown: Default::default(),
            },
            call,
            call_unknown: Default::default(),
        }),
    }
}

fn completed_execution() -> ToolExecution {
    let call_id = "direct-completed";
    ToolExecution {
        call: model_tool_call(
            call_id,
            "read_file",
            json!({
                "path": "completed.txt",
                "opaque_payload": {
                    "action_id": "user data",
                    "configuration": "user data",
                    "receipt": "user data"
                }
            }),
        ),
        state: ToolExecutionState::completed(Message::tool_success_text(
            call_id.to_string(),
            "read_file".to_string(),
            "completed direct result",
        )),
    }
}

fn completed_failure_execution() -> ToolExecution {
    let call_id = "direct-completed-failure";
    ToolExecution {
        call: model_tool_call(
            call_id,
            "read_file",
            json!({ "path": "missing-completed.txt" }),
        ),
        state: ToolExecutionState::completed(Message::tool_failure_text(
            call_id.to_string(),
            "read_file".to_string(),
            "completed direct failure",
        )),
    }
}

fn program_execution(message_count: usize) -> ToolExecution {
    let execution_id = crate::core::features::programmatic_tool_calling::typescript_execution_id(
        message_count,
        "program-call",
        0,
    );
    let operation_id = |kind: &str, index: u8| format!("{execution_id}:{kind}:{index}");
    let pre_id = operation_id("tool", 2);
    let pending_id = operation_id("tool", 3);
    let post_id = operation_id("tool", 4);
    let resolved_id = operation_id("tool", 5);
    let rejected_id = operation_id("tool", 6);
    let pre_call = external_read_call(&pre_id, ToolOrigin::Programmatic, "pre.txt");
    let pending_call = external_read_call(&pending_id, ToolOrigin::Programmatic, "pending.txt");
    let post_call = external_read_call(&post_id, ToolOrigin::Programmatic, "effective-post.txt");
    let operations = vec![
        ProgramOperationRecord::InternalResolved {
            unknown: Default::default(),
            id: operation_id("step", 0),
            value: json!(1_700_000_000_000_u64),
        },
        ProgramOperationRecord::InternalRejected {
            unknown: Default::default(),
            id: operation_id("step", 1),
            error: json!({ "name": "SyntaxError", "message": "unexpected end of JSON" }),
        },
        ProgramOperationRecord::ExternalPending {
            id: pre_call.call_id.clone(),
            function: program_function("read_file", json!({ "path": "pre.txt" })),
            pending: Box::new(PendingProgramOperation {
                external: PendingExternalCall::awaiting_pre_hook(
                    pre_call,
                    vec!["hook-program-pre".to_string()],
                ),
                requested_sleep_seconds: None,
            }),
        },
        ProgramOperationRecord::ExternalPending {
            id: pending_call.call_id.clone(),
            function: program_function("read_file", json!({ "path": "pending.txt" })),
            pending: Box::new(PendingProgramOperation {
                external: PendingExternalCall::pending(pending_call, None),
                requested_sleep_seconds: None,
            }),
        },
        ProgramOperationRecord::ExternalPending {
            id: post_call.call_id.clone(),
            function: program_function("read_file", json!({ "path": "original-post.txt" })),
            pending: Box::new(PendingProgramOperation {
                external: PendingExternalCall {
                    stage: ExternalCallStage::AwaitingPostHook {
                        hook_action_id: hook_action_id(
                            &post_call.action_id,
                            HookPoint::PostToolCall,
                        ),
                        hook_binding_ids: vec!["hook-program-post".to_string()],
                        result: successful_tool_result("raw program result"),
                        duration_ms: None,
                        unknown: Default::default(),
                        result_unknown: Default::default(),
                    },
                    call: post_call,
                    call_unknown: Default::default(),
                },
                requested_sleep_seconds: None,
            }),
        },
        ProgramOperationRecord::ExternalResolved {
            unknown: Default::default(),
            id: resolved_id,
            function: program_function("read_file", json!({ "path": "resolved.txt" })),
            value: json!({ "path": "resolved.txt", "content": "resolved" }),
            content: vec![ContentBlock::image("cHJldmlldw==", "image/png")],
        },
        ProgramOperationRecord::ExternalRejected {
            unknown: Default::default(),
            id: rejected_id,
            function: program_function("read_file", json!({ "path": "missing.txt" })),
            error: json!({ "code": "not_found", "message": "missing.txt was not found" }),
            content: vec![text_block("external failure context")],
        },
    ];
    ToolExecution {
        call: model_tool_call(
            "program-call",
            "run_typescript",
            json!({ "code": fixture_program_code() }),
        ),
        state: ToolExecutionState::program_pending(
            ProgramExecution::restore(
                fixture_program_code().to_string(),
                operations.into_iter().map(ProgramOperation::from).collect(),
                0,
                Default::default(),
            )
            .unwrap(),
        ),
    }
}

fn fixture_program_code() -> &'static str {
    r#"async function main() {
  await step(() => 1700000000000);
  try {
    await step(() => { throw new SyntaxError("unexpected end of JSON"); });
  } catch (_) {}
  return Promise.allSettled([
    tools.file_system.read_file({ path: "pre.txt" }),
    tools.file_system.read_file({ path: "pending.txt" }),
    tools.file_system.read_file({ path: "original-post.txt" }),
    tools.file_system.read_file({ path: "resolved.txt" }),
    tools.file_system.read_file({ path: "missing.txt" })
  ]);
}"#
}

fn program_function(name: &str, arguments: Value) -> ToolFunction {
    ToolFunction {
        unknown: Default::default(),
        name: name.to_string(),
        arguments,
    }
}

fn external_read_call(call_id: &str, origin: ToolOrigin, path: &str) -> ExternalToolCall {
    ExternalToolCall {
        action_id: crate::core::tools::external::effect_id_for_operation(origin, call_id),
        call_id: call_id.to_string(),
        origin,
        call: ExternalTool::RuntimeBuiltin {
            name: RuntimeBuiltinToolName::FileSystemReadFile,
            invocation_name: "read_file".to_string(),
            arguments: json!({ "path": path }),
        },
    }
}

fn model_tool_call(id: &str, name: &str, arguments: Value) -> ToolCall {
    ToolCall {
        id: id.to_string(),
        name: name.to_string(),
        arguments,
        argument_error: None,
    }
}

fn successful_tool_result(text: &str) -> ToolResult {
    ToolResult::Success {
        content: vec![text_block(text)],
        structured_content: StructuredContent::present(json!({ "text": text })),
        meta: Some(serde_json::Map::from_iter([(
            "fixture".to_string(),
            json!({ "opaque": true }),
        )])),
    }
}

fn terminal_case(file_name: &'static str, outcome: TurnOutcome) -> FixtureCase {
    let mut state = historical_state();
    let turn_id = file_name.trim_end_matches(".json").to_string();
    state.last_finished_turn_id = Some(turn_id.clone());
    state.turn = TurnState::Terminal {
        unknown: Default::default(),
        turn_id,
        outcome,
    };
    FixtureCase { file_name, state }
}

fn text_block(text: &str) -> ContentBlock {
    ContentBlock::text(text.to_string())
}

fn protocol_error(code: &str, message: &str) -> ProtocolError {
    ProtocolError {
        code: code.to_string(),
        message: message.to_string(),
        retryable: false,
        details: json!({ "fixture": true }),
    }
}
