//! Harness Core: one session interface over the Harness Step Protocol.
//!
//! `HarnessSession` is the crate-visible seam. Lifecycle state, reducers,
//! checkpoint conversion, resolved-tool construction, and code-mode evaluation are
//! private implementation modules behind it.

mod action_id;
mod capabilities;
mod checkpoint;
mod compiled_config;
pub(crate) mod config;
mod conversation;
mod error;
mod features;
mod helpers;
mod hooks;
mod model_context;
mod model_input_budget;
mod model_input_projection;
mod older_images;
mod pending_input;
mod prompt;
mod router;
mod session;
mod state;
mod step_protocol;
pub(crate) mod tools;
mod turn;
mod wire;

#[cfg(test)]
mod contract;
#[cfg(test)]
pub(crate) mod testing;
pub(crate) use checkpoint::Checkpoint;
#[allow(unused_imports)]
pub(crate) use checkpoint::{
    checkpoint_requires_newer_reader, checkpoint_requires_newer_reader_from,
};
pub(crate) use config::HarnessConfig;
pub(crate) use conversation::{ConversationCut, ConversationSeed, SpawnContext};
pub(crate) use error::RestoreError;
#[cfg(feature = "python-binding")]
pub(crate) use features::file_system::{BashTimeout, BashTimeoutSettings, restored_bash_call};
#[cfg(test)]
pub(crate) use features::large_output::Policy as LargeOutputPolicy;
pub(crate) use features::permissions::{PermissionPolicy, UnmatchedToolPattern};
#[cfg(test)]
pub(crate) use features::programmatic_tool_calling::ManualClock;
pub(crate) use features::usage::CommittedTokenUsage;
#[cfg(feature = "python-binding")]
pub(crate) use helpers::{NormalizedImage, normalize_image_bytes};
// The result Core keeps for a tool call that no file holds. A Runtime that runs a tool call of
// its own, outside the Turns, holds that call's result to the same limit.
#[cfg(feature = "python-binding")]
pub(crate) use features::large_output::hard_limited_tool_result;
// The results Core gives a tool call a Hook skipped or whose Hook failed. A Runtime that runs a
// tool call of its own, outside the Turns, answers it as Core answers the model's call.
#[cfg(feature = "python-binding")]
pub(crate) use hooks::{
    hook_failure_tool_result, post_tool_call_result_inconsistency, skipped_tool_result,
};
// Under test, the `testing` list below re-exports it.
#[cfg(all(feature = "python-binding", not(test)))]
pub(crate) use hooks::HookToolKey;
pub(crate) use session::HarnessSession;
pub(crate) use step_protocol::{HarnessApplyResult, HarnessInput, Inspection};
pub(crate) use wire::content::ContentBlock;
pub(crate) use wire::message::Message;

#[cfg(feature = "benchmark")]
pub(crate) use features::tool_discovery::run_benchmark as run_tool_discovery_benchmark;

// Internal-state vocabulary remains available only to white-box tests. The
// production interface above stays small.
#[cfg(test)]
#[allow(unused_imports)]
pub(crate) use testing::{
    AcceptedToolResult, Action, ActionAbandonedCause, ActivePhase, ActiveTurn,
    AgentCompletionAcceptance, AssistantPart, AssistantRole, AssistantSemanticPart,
    BackgroundProcessMode, BashDescriptions, CandidateDiscardCause, CandidateMessage,
    CommandEnvironment, CommandState, CompactionBudget, CompactionPolicy, CompactionTrigger,
    CompletionActionKind, CompletionCandidate, CompletionFinishReason, CompletionHookOutput,
    CompletionPurpose, CompletionResult, CompletionResultPart, CompletionResultSemanticPart,
    ContextSettings, ExternalCallStage, ExternalTool, ExternalToolCall, HarnessConfigurationChange,
    HarnessSettings, HookBinding, HookCall, HookPoint, HookResult, HookSelector, HookToolCall,
    HookToolKey, HookToolTarget, ImageCostRule, ImageDeliveryMode, ImageDeliverySettings,
    InputModality, ModelFacts, ModelInputUpdate, ModelMessageUpdate, ModelToolCatalogUpdate,
    Notification, NotificationLevel, NotificationSource, PendingActionInspection,
    PendingLifecycleHook, PreAgentTurnOutput, PreToolCallOutput, ProcessTerminalStatus,
    ProgramExecution, ProgrammaticToolSettings, ProtocolError, ProvidedToolCall,
    ProvidedToolDefinition, ProvidedToolExposure, ReasoningContent, RuntimeBuiltinToolCall,
    RuntimeBuiltinToolName, SessionStatus, SkillDefinition, StateInspection, StoredMessageSource,
    StructuredContent, SubagentMode, TokenUsage, ToolArguments, ToolBatch, ToolCall, ToolContext,
    ToolDefinition, ToolExecution, ToolExecutionState, ToolGroupDefinition, ToolGroupMetadata,
    ToolOrigin, ToolOutcome, ToolResult, ToolSettings, ToolTarget, Turn, TurnOutcome, TurnSettings,
    UserMessageMode,
};

use std::sync::Arc;

use crate::core::compiled_config::CompiledConfig;
use crate::core::config::HarnessConfigUpdate;
use crate::core::error::CoreError;
use crate::core::features::catalogs::CatalogPlacement;
use crate::core::features::compaction::{
    CompactionLimits, EstimateCorrection, RequestMeasurements, corrected_request_tokens,
    next_turn_compaction_unfit,
};
use crate::core::features::instructions;
use crate::core::features::subagents;
use crate::core::model_context::ModelContext;
use crate::core::pending_input::PendingInput;
use crate::core::prompt::{configuration_update_changes_system_prompt, generated_system_prompt};
use crate::core::router::reduce;
use crate::core::state::{HarnessState, TurnState};
use crate::core::step_protocol::DeterminismContext;
use crate::core::step_protocol::HarnessCommand;
use crate::core::step_protocol::{Outcome, Transition};
use crate::core::tools::resolved::ResolvedTools;
use crate::core::wire::message::StoredMessage;

pub(crate) fn hook_tool_catalog(config: &HarnessConfig) -> Vec<hooks::HookToolKey> {
    tools::resolved::hook_tool_catalog(config)
}

/// The key of the tool a top-level model call named `name` reaches, or `None`
/// when no top-level tool has that name.
pub(crate) fn direct_tool_key(config: &HarnessConfig, name: &str) -> Option<hooks::HookToolKey> {
    tools::resolved::direct_tool_key(config, name)
}

/// Checks one permission rule pattern with the same glob syntax that policy
/// evaluation uses, so a Runtime can reject it before it creates a Session.
/// An argument pattern must also use one separator spelling.
pub(crate) fn validate_permission_pattern(pattern: &str, arguments: bool) -> Result<(), String> {
    let field = if arguments {
        features::permissions::PermissionPatternField::Arguments
    } else {
        features::permissions::PermissionPatternField::Tools
    };
    features::permissions::validate_permission_pattern(pattern, field)
}

/// The namespace that a `tools` pattern names, as
/// [`unmatched_permission_tool_patterns`] reads it, so a Runtime can tell a
/// pattern that a tool catalog can disprove from one it never can. `None` when
/// the pattern names no one namespace.
pub(crate) fn permission_tool_pattern_namespace(pattern: &str) -> Result<Option<String>, String> {
    features::permissions::permission_tool_pattern_namespace(pattern)
}

/// The `tools` patterns of `policy` that name a namespace of `tool_ids` but
/// match none of its tools, read with the glob syntax that policy evaluation
/// uses, so a Runtime can reject a rule that never applies.
pub(crate) fn unmatched_permission_tool_patterns(
    policy: &PermissionPolicy,
    tool_ids: &[String],
    open_namespaces: &[String],
) -> Vec<UnmatchedToolPattern> {
    policy.unmatched_tool_patterns(tool_ids, open_namespaces)
}

/// The decision of `policy` for one call of the provided tool `tool_id` with
/// `arguments`, as Core reaches it for the same call in a Turn, so a Runtime
/// applies it to a call it runs outside the Turns.
pub(crate) fn provided_tool_permission_decision(
    policy: &PermissionPolicy,
    tool_id: &str,
    arguments: &serde_json::Value,
) -> features::permissions::PermissionDecision {
    policy.evaluate_provided_tool(tool_id, arguments)
}

/// The error code and the sentence for `arguments`, the ones a `pre_tool_call`
/// hook left, when they do not fit the provided tool `tool` that declares
/// `input_schema`, as the call reads them in a Turn, or `None` when they fit. A
/// Runtime applies them to a call it runs outside the Turns, so that it states
/// the failure as a Turn does and names it by the same code.
/// `model_arguments` are the ones the call carried before its hooks: the fields
/// they name stay allowed, so a hook that passes them on behaves as the call
/// would without it.
pub(crate) fn provided_tool_hook_arguments_rejection(
    tool: &str,
    input_schema: &serde_json::Value,
    model_arguments: &serde_json::Value,
    arguments: &serde_json::Value,
) -> Option<(&'static str, String)> {
    let closed = tools::arguments::hook_arguments_schema(input_schema, model_arguments);
    let schema = closed.as_ref().unwrap_or(input_schema);
    // No built-in tool, and so no agent types: only a provided tool is reached
    // this way, and it has neither a Core-owned domain rule nor a sentence of
    // its own for a schema error.
    tools::arguments::validate_arguments(None, schema, arguments, &[])
        .err()
        .map(|rejection| {
            (
                hooks::INVALID_PRE_TOOL_CALL_ARGUMENTS_CODE,
                hooks::invalid_pre_tool_call_arguments_message(
                    tool,
                    &rejection.detail_without_values(input_schema),
                ),
            )
        })
}

pub(crate) fn initial_state(config: HarnessConfig) -> Result<HarnessState, CoreError> {
    initial_state_with_history(config, Vec::new())
}

pub(crate) fn initial_state_with_history(
    config: HarnessConfig,
    initial_history: Vec<Message>,
) -> Result<HarnessState, CoreError> {
    if config.task_id.trim().is_empty() {
        return Err(CoreError::invalid_configuration(
            "task_id",
            "task_id must not be empty",
        ));
    }
    let compiled = CompiledConfig::compile(config)?;
    let messages = import_initial_history(
        compiled.config(),
        compiled
            .resolved_tools()
            .tool_group_inventory_prompt_section(),
        initial_history,
    )?;
    Ok(HarnessState {
        unknown: Default::default(),
        compiled: Arc::new(compiled),
        context: ModelContext::new(messages),
        compaction_count: 0,
        last_reported_context_tokens: None,
        estimate_correction: EstimateCorrection::NONE,
        exact_request_tokens: None,
        rebuilt_since_reply: false,
        committed_token_usage: None,
        turn_token_usage: None,
        turn: TurnState::idle(),
        last_finished_turn_id: None,
        pending_input: PendingInput::default(),
        tool_catalog: Default::default(),
    })
}

pub(crate) fn import_initial_history(
    config: &HarnessConfig,
    tool_group_inventory_prompt_section: &str,
    initial_history: Vec<Message>,
) -> Result<Vec<StoredMessage>, CoreError> {
    if initial_history.is_empty() {
        return Ok(Vec::new());
    }
    let mut messages = vec![StoredMessage::generated_system(Message::system_text(
        generated_system_prompt(config, tool_group_inventory_prompt_section),
    ))];
    for message in initial_history {
        message.validate()?;
        messages.push(StoredMessage::visible(message));
    }
    Ok(messages)
}

pub(crate) fn reconfigure_in_place(
    state: &mut HarnessState,
    update: HarnessConfigUpdate,
) -> Result<(), CoreError> {
    let rebuild_system_prompt = configuration_update_changes_system_prompt(state.config(), &update);
    // Build and validate the whole next configuration before touching state so
    // this operation remains locally atomic as well as session-atomic.
    let next = planned_config(state.config(), update)?;
    // Settings such as `model_wait` add or remove direct-only tools, which the
    // tool section of the system prompt names.
    let rebuild_system_prompt = rebuild_system_prompt
        || state.resolved_tools().tool_group_inventory_prompt_section()
            != next.resolved_tools().tool_group_inventory_prompt_section();
    // Rewriting the system prompt in place invalidates the provider KV cache for
    // the whole history. A catalog change takes this path when the catalogs live
    // in the system prompt. When the catalogs are instructions
    // (`CatalogPlacement::Instructions`), the system prompt is rewritten only
    // when its own text changes; a catalog change is appended as instructions
    // before the next Turn, context command or compaction.
    let system_prompt = generated_system_prompt(
        next.config(),
        next.resolved_tools().tool_group_inventory_prompt_section(),
    );
    let keeps_system_prompt = next.config().settings.context.catalogs
        == CatalogPlacement::Instructions
        && system_prompt == state.generated_system_prompt();
    let patched_messages =
        if rebuild_system_prompt && !state.context.is_empty() && !keeps_system_prompt {
            Some(patched_system_prompt(
                state.context.messages(),
                system_prompt,
            )?)
        } else {
            None
        };
    let measurements = carried_measurements(
        &state.config().settings.context,
        next.config(),
        next.resolved_tools(),
        patched_messages
            .as_deref()
            .unwrap_or_else(|| state.context.messages()),
        RequestMeasurements::of(state),
    )?;
    instructions::validate_settings(
        state,
        next.config(),
        next.resolved_tools(),
        measurements.correction,
    )?;
    // Settings can add or remove direct tools such as `wait`, so compare the
    // compiled model tool list as well as the prompt and capability sources.
    let tool_catalog_changed = tool_catalog_source_changed(state.config(), next.config())
        || state.resolved_tools().top_level_tools() != next.resolved_tools().top_level_tools();
    let current_image_delivery = state.config().settings.context.effective_image_delivery();
    let next_image_delivery = next.config().settings.context.effective_image_delivery();
    let agent_image_delivery_changed = current_image_delivery.agent != next_image_delivery.agent;
    store_measurements(state, measurements);
    state.compiled = Arc::new(next);
    state
        .pending_input
        .retain_recent(state.config().settings.context.notifications.recent_ids);
    if tool_catalog_changed {
        state.mark_tool_catalog_changed();
    }
    if let Some(messages) = patched_messages {
        state.context.replace_messages(messages);
    } else if agent_image_delivery_changed && !state.context.is_empty() {
        state.context.mark_projection_replacement();
    }
    Ok(())
}

/// Applies to a Session restored under new settings the rule a reconfiguration
/// applies, from `previous`, the context settings its checkpoint was taken
/// under.
pub(crate) fn move_from_settings(
    state: &mut HarnessState,
    previous: &config::ContextSettings,
) -> Result<(), CoreError> {
    let measurements = carried_measurements(
        previous,
        state.config(),
        state.resolved_tools(),
        state.context.messages(),
        RequestMeasurements::of(state),
    )?;
    store_measurements(state, measurements);
    Ok(())
}

/// What a Session keeps of its request measurements when its context settings
/// move from `current` to those of `next`, once the move is checked.
///
/// The correction, the provider's last reported size and an exact count all
/// measured requests under the old model facts and image delivery, so new ones
/// start over with none of them. So does the guard against compacting twice:
/// a compaction under the old facts says nothing about whether one under the
/// new facts fits, so the new model's first refusal compacts. New model facts are refused when the next
/// turn could not carry `messages` under them, counted as that turn's check
/// will count them.
fn carried_measurements(
    current: &config::ContextSettings,
    next: &HarnessConfig,
    next_tools: &ResolvedTools,
    messages: &[StoredMessage],
    measured: RequestMeasurements,
) -> Result<RequestMeasurements, CoreError> {
    let measurements = if CompactionLimits::model_facts_changed(current, &next.settings.context) {
        RequestMeasurements {
            last_reported: None,
            correction: EstimateCorrection::NONE,
            exact: None,
            rebuilt_since_reply: false,
        }
    } else {
        measured
    };
    let context = &next.settings.context;
    // A new image limit alone is no model switch: the context the Session carries
    // still fits as it did.
    if context.model_facts.without_image_limit() != current.model_facts.without_image_limit() {
        validate_model_switch(next, next_tools, messages, measurements)?;
    } else if context.compaction_model_window != current.compaction_model_window {
        validate_compaction_window_switch(next, next_tools, messages, measurements)?;
    }
    Ok(measurements)
}

/// Refuses a new compaction model window, the agent model unchanged, only when
/// the next turn's automatic compaction could not start under it. The refusal
/// names the compaction model's window. Without a separate window, compaction
/// runs on the agent model, so the agent model's check applies.
fn validate_compaction_window_switch(
    config: &HarnessConfig,
    resolved_tools: &ResolvedTools,
    messages: &[StoredMessage],
    measurements: RequestMeasurements,
) -> Result<(), CoreError> {
    let Some(window) = config.settings.context.compaction_model_window else {
        return validate_model_switch(config, resolved_tools, messages, measurements);
    };
    let Some(unfit) = next_turn_compaction_unfit(config, resolved_tools, messages, measurements)?
    else {
        return Ok(());
    };
    Err(CoreError::context_does_not_fit(
        "settings.context.compaction_model_window",
        format!(
            "the Session's context cannot move to a compaction model with a {}-token \
             context window: {}",
            window.context_window,
            unfit.error().message
        ),
    ))
}

/// Refuses a Session created from a seed it could not carry, by the rules a
/// model switch applies. With a separate compaction model, the agent model's
/// check already plans the compaction under that model's window; a seed whose
/// compaction would fit on the agent model is refused naming the compaction
/// model's window, since that window is what does not fit. A seed that fits
/// neither keeps the agent model's `model_facts` refusal.
pub(crate) fn validate_seeded_create(
    config: &HarnessConfig,
    resolved_tools: &ResolvedTools,
    messages: &[StoredMessage],
    measurements: RequestMeasurements,
) -> Result<(), CoreError> {
    let Err(refused) = validate_model_switch(config, resolved_tools, messages, measurements) else {
        return Ok(());
    };
    if config.settings.context.compaction_model_window.is_none() {
        return Err(refused);
    }
    let mut on_agent_model = config.clone();
    on_agent_model.settings.context.compaction_model_window = None;
    if validate_model_switch(&on_agent_model, resolved_tools, messages, measurements).is_err() {
        return Err(refused);
    }
    validate_compaction_window_switch(config, resolved_tools, messages, measurements)
}

fn store_measurements(state: &mut HarnessState, measurements: RequestMeasurements) {
    state.last_reported_context_tokens = measurements.last_reported;
    state.estimate_correction = measurements.correction;
    state.exact_request_tokens = measurements.exact;
    state.rebuilt_since_reply = measurements.rebuilt_since_reply;
}

/// Refuses new model facts only when the Session's context could not be carried
/// under them: the context is at or above the new compaction threshold and the
/// automatic compaction the next Turn would start cannot fit the new budgets.
/// Context the next Turn can compact is accepted. Without compaction nothing
/// shrinks the context, so it must fit the new context window as it is.
pub(crate) fn validate_model_switch(
    config: &HarnessConfig,
    resolved_tools: &ResolvedTools,
    messages: &[StoredMessage],
    measurements: RequestMeasurements,
) -> Result<(), CoreError> {
    let facts = &config.settings.context.model_facts;
    if config.settings.context.compaction_threshold().is_none() {
        if messages.is_empty() {
            return Ok(());
        }
        let tokens = corrected_request_tokens(
            &config.settings,
            resolved_tools.top_level_tools(),
            messages,
            measurements,
        )?;
        if tokens < facts.context_window {
            return Ok(());
        }
        return Err(CoreError::context_does_not_fit(
            "settings.context.model_facts",
            format!(
                "the Session's context cannot move to a model with a {}-token context window \
                 and compaction disabled: the context needs about {tokens} tokens",
                facts.context_window
            ),
        ));
    }
    let Some(unfit) = next_turn_compaction_unfit(config, resolved_tools, messages, measurements)?
    else {
        return Ok(());
    };
    Err(CoreError::context_does_not_fit(
        "settings.context.model_facts",
        format!(
            "the Session's context cannot move to a model with a {}-token context window \
             and a compaction threshold of {}: {}",
            facts.context_window,
            facts.compaction_threshold,
            unfit.error().message
        ),
    ))
}

fn patched_system_prompt(
    messages: &[StoredMessage],
    system_prompt: String,
) -> Result<Vec<StoredMessage>, CoreError> {
    let mut messages = messages.to_vec();
    if let Some(index) = messages.iter().position(StoredMessage::is_generated_system)
        && index != 0
    {
        return Err(CoreError::invariant(
            "generated system prompt must be the first system message",
        ));
    }
    match messages.first_mut() {
        Some(stored) if stored.is_generated_system() => {
            let Message::System { content, .. } = &mut stored.message else {
                return Err(CoreError::invariant(
                    "generated system message has a non-system role",
                ));
            };
            match content.first_mut() {
                Some(block) if matches!(block.block(), rmcp::model::ContentBlock::Text(_)) => {
                    if let rmcp::model::ContentBlock::Text(text) = block.block_mut() {
                        text.text = system_prompt;
                    }
                }
                _ => content.insert(0, ContentBlock::text(system_prompt)),
            }
        }
        Some(_) | None => messages.insert(
            0,
            StoredMessage::generated_system(Message::system_text(system_prompt)),
        ),
    }
    Ok(messages)
}

fn tool_catalog_source_changed(current: &HarnessConfig, next: &HarnessConfig) -> bool {
    current.settings.tools.command_environment != next.settings.tools.command_environment
        || current.settings.tools.bash != next.settings.tools.bash
        || current
            .settings
            .tools
            .subagents
            .changes_tool_catalog(&next.settings.tools.subagents)
        || current
            .settings
            .prompts
            .tool_text_changed(&next.settings.prompts)
        || current.capabilities.tool_groups != next.capabilities.tool_groups
        || current.capabilities.skills != next.capabilities.skills
        || current.plugins.len() != next.plugins.len()
        || current
            .plugins
            .iter()
            .zip(&next.plugins)
            .any(|(current, next)| {
                current.capabilities.tool_groups != next.capabilities.tool_groups
                    || current.capabilities.skills != next.capabilities.skills
            })
}

/// Applies an update to a configuration and validates the result.
///
/// Pure: it either returns a fully valid configuration or an error, so the
/// caller can swap it in with no intermediate state to undo.
fn planned_config(
    current: &HarnessConfig,
    update: HarnessConfigUpdate,
) -> Result<CompiledConfig, CoreError> {
    let mut next = current.clone();
    if let Some(settings) = update.settings {
        if current.settings.tools.permissions != settings.tools.permissions {
            return Err(CoreError::invalid_configuration(
                "settings.tools.permissions",
                "settings.tools.permissions cannot be reconfigured after session creation",
            ));
        }
        subagents::validate_reconfiguration(
            &current.settings.tools.subagents,
            &settings.tools.subagents,
        )
        .map_err(|detail| CoreError::invalid_configuration("settings.tools.subagents", detail))?;
        validate_builtin_reconfiguration(&current.settings.tools, &settings.tools)?;
        next.settings = settings;
    }
    if let Some(capabilities) = update.capabilities {
        next.capabilities = capabilities;
    }
    if let Some(skill_catalog_fingerprint) = update.skill_catalog_fingerprint {
        next.skill_catalog_fingerprint = Some(skill_catalog_fingerprint);
    }
    if let Some(plugins) = update.plugins {
        next.plugins = plugins;
    }
    if let Some(system_instructions) = update.system_instructions {
        next.system_instructions = system_instructions;
    }

    CompiledConfig::compile(next)
}

/// Built-in feature switches shape the model tool catalog and system prompt, so
/// they stay fixed for the Session lifetime.
fn validate_builtin_reconfiguration(
    current: &config::ToolSettings,
    next: &config::ToolSettings,
) -> Result<(), CoreError> {
    let unchanged = [
        (
            "settings.tools.file_system",
            current.file_system.is_enabled() == next.file_system.is_enabled(),
        ),
        ("settings.tools.skills", current.skills == next.skills),
        (
            "settings.tools.programmatic.mode",
            current.programmatic.mode == next.programmatic.mode,
        ),
        (
            "settings.tools.programmatic.sleep",
            current.programmatic.sleep == next.programmatic.sleep,
        ),
        ("settings.tools.sessions", current.sessions == next.sessions),
    ];
    for (field, unchanged) in unchanged {
        if !unchanged {
            return Err(CoreError::invalid_configuration(
                field,
                format!("{field} cannot be reconfigured after session creation"),
            ));
        }
    }
    Ok(())
}

pub(crate) fn advance_in_place(
    state: &mut HarnessState,
    command: HarnessCommand,
    determinism: DeterminismContext,
) -> Result<Transition, CoreError> {
    let Outcome {
        actions,
        observations,
    } = reduce(state, command, determinism)?;
    state.commit_model_input_changes()?;
    Ok(Transition {
        effects: actions,
        observations,
    })
}

pub(crate) fn require_action_id(expected: &str, actual: &str) -> Result<(), CoreError> {
    if expected == actual {
        return Ok(());
    }
    Err(CoreError::invalid_command(format!(
        "action result mismatch: expected {expected:?}, got {actual:?}"
    )))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::testing::*;
    use crate::core::wire::content::ResourceContents;

    #[test]
    fn initial_history_survives_checkpoint_restore_without_generated_prompt_duplication() {
        let config = config();
        let initial_history = vec![
            Message::system_text("Imported system context"),
            Message::user(vec![
                ContentBlock::text("Find the document"),
                ContentBlock::image("aW1hZ2U=", "image/png"),
            ]),
            Message::assistant(vec![
                AssistantPart::Semantic(AssistantSemanticPart::Reasoning {
                    unknown: Default::default(),
                    content: vec![
                        ReasoningContent::Text {
                            unknown: Default::default(),
                            text: "Need the file".to_string(),
                        },
                        ReasoningContent::Summary {
                            unknown: Default::default(),
                            text: "Inspect the requested file".to_string(),
                        },
                    ],
                    meta: None,
                }),
                AssistantPart::Content(ContentBlock::text("I will inspect it.")),
                AssistantPart::Semantic(AssistantSemanticPart::ToolCall {
                    unknown: Default::default(),
                    id: "lookup-1".to_string(),
                    name: "lookup".to_string(),
                    arguments: ToolArguments::Json {
                        unknown: Default::default(),
                        raw: r#"{"path":"/workspace/doc.md"}"#.to_string(),
                        value: json!({"path": "/workspace/doc.md"}),
                    },
                    meta: None,
                }),
            ]),
            Message::tool_success(
                "lookup-1".to_string(),
                "lookup".to_string(),
                vec![ContentBlock::resource(
                    ResourceContents::TextResourceContents {
                        uri: "file:///workspace/doc.md".to_string(),
                        mime_type: Some("text/markdown".to_string()),
                        text: "Document contents".to_string(),
                        meta: None,
                    },
                )],
            ),
        ];

        let session =
            crate::core::HarnessSession::create_with_history(config.clone(), initial_history)
                .unwrap();
        let checkpoint = session.checkpoint().unwrap();
        let checkpoint_value = serde_json::to_value(&checkpoint).unwrap();
        assert!(checkpoint_value.get("configuration").is_none());
        let messages: Vec<StoredMessage> =
            serde_json::from_value(checkpoint_value["context"]["messages"].clone()).unwrap();
        assert_eq!(
            messages
                .iter()
                .map(|stored| message_role(&stored.message))
                .collect::<Vec<_>>(),
            [Role::System, Role::User, Role::Assistant, Role::Tool]
        );
        assert_eq!(message_content(&messages[0].message).len(), 1);
        assert_eq!(message_text(&messages[0]), "Imported system context");
        assert!(matches!(
            message_content(&messages[1].message)[1].block(),
            rmcp::model::ContentBlock::Image(_)
        ));
        assert_eq!(messages[2].message.tool_calls()[0].id, "lookup-1");
        let Message::Tool {
            tool_call_id,
            content,
            ..
        } = &messages[3].message
        else {
            panic!("expected tool message")
        };
        assert_eq!(tool_call_id, "lookup-1");
        assert!(matches!(
            content[0].block(),
            rmcp::model::ContentBlock::Resource(_)
        ));

        let encoded = serde_json::to_string(&checkpoint).unwrap();
        let restored = crate::core::HarnessSession::restore(
            config,
            crate::core::Checkpoint::load(&encoded).unwrap(),
            0,
        )
        .unwrap();
        assert_eq!(restored.checkpoint().unwrap(), checkpoint);
    }

    #[test]
    fn initial_history_preserves_system_messages_at_any_position() {
        let config = config();
        let initial_history = vec![
            Message::user_text("Existing turn"),
            Message::system_text("Late system prompt"),
        ];
        let state = initial_state_with_history(config, initial_history).unwrap();
        assert_eq!(
            message_role(&state.context.messages()[1].message),
            Role::User
        );
        assert_eq!(
            message_role(&state.context.messages()[2].message),
            Role::System
        );
    }

    #[test]
    fn reconfigure_updates_runtime_limits_and_existing_system_message() {
        let mut settings = config().settings;
        settings.turn.max_iterations = Some(2);
        settings.context.compaction = CompactionPolicy::Automatic;
        settings.context.model_facts.compaction_threshold = 40_000;
        settings.tools.programmatic.max_effects = 64;
        settings.tools.programmatic.max_operations = 512;
        let state = reconfigure(
            started(),
            HarnessConfigUpdate {
                system_instructions: Some("updated system".to_string()),
                settings: Some(settings),
                capabilities: None,
                skill_catalog_fingerprint: None,
                plugins: None,
            },
        )
        .unwrap();

        assert_eq!(state.config().system_instructions, "updated system");
        assert_eq!(state.config().settings.turn.max_iterations, Some(2));
        assert_eq!(
            state.config().settings.context.compaction_threshold(),
            Some(40_000)
        );
        assert_eq!(state.config().settings.tools.programmatic.max_effects, 64);
        assert_eq!(
            state.config().settings.tools.programmatic.max_operations,
            512
        );
        assert_eq!(
            message_role(&state.context.messages()[0].message),
            Role::System
        );
        assert!(message_text(&state.context.messages()[0]).contains("updated system"));
    }

    #[test]
    fn reconfigure_rebuilds_the_hook_binding_index() {
        let mut initial = config();
        add_tool_hook(
            &mut initial,
            "write-hook",
            HookPoint::PreToolCall,
            0,
            HookToolTarget::Filesystem,
            "file_system.write_file",
        );
        let state = initial_state(initial).unwrap();
        let write_key = HookToolKey {
            target: HookToolTarget::Filesystem,
            qualified_name: "file_system.write_file".to_string(),
        };
        let read_key = HookToolKey {
            target: HookToolTarget::Filesystem,
            qualified_name: "file_system.read_file".to_string(),
        };
        assert_eq!(
            state
                .hook_binding_index()
                .select(HookPoint::PreToolCall, Some(&write_key)),
            ["write-hook"]
        );

        let mut replacement = config();
        add_tool_hook(
            &mut replacement,
            "read-hook",
            HookPoint::PreToolCall,
            0,
            HookToolTarget::Filesystem,
            "file_system.read_file",
        );
        let state = reconfigure(
            state,
            HarnessConfigUpdate {
                capabilities: Some(replacement.capabilities),
                ..HarnessConfigUpdate::default()
            },
        )
        .unwrap();

        assert!(
            state
                .hook_binding_index()
                .select(HookPoint::PreToolCall, Some(&write_key))
                .is_empty()
        );
        assert_eq!(
            state
                .hook_binding_index()
                .select(HookPoint::PreToolCall, Some(&read_key)),
            ["read-hook"]
        );
    }

    #[test]
    fn reconfigure_does_not_make_subagents_mutable() {
        let state = started();
        let mut settings = state.config().settings.clone();
        settings.tools.subagents = SubagentMode::Disabled;

        let error = reconfigure(
            state,
            HarnessConfigUpdate {
                settings: Some(settings),
                ..HarnessConfigUpdate::default()
            },
        )
        .unwrap_err();

        assert_eq!(
            error.detail(),
            "settings.tools.subagents cannot be reconfigured after session creation"
        );
    }

    /// *Prepare*: A started Session whose children do not wake it while it is idle.
    /// *Do*: Reconfigure it under a tree policy whose children wake the idle parent.
    /// *Assert*: The change is accepted, and the system message now tells the model so.
    #[test]
    fn reconfigure_adopts_the_tree_policy_for_children_waking_the_parent() {
        // Prepare
        let state = started();
        let mut settings = state.config().settings.clone();
        settings.tools.subagents = serde_json::from_value(json!({
            "mode": "enabled",
            "children_wake_idle_parent": true,
        }))
        .unwrap();

        // Do
        let state = reconfigure(
            state,
            HarnessConfigUpdate {
                settings: Some(settings),
                ..HarnessConfigUpdate::default()
            },
        )
        .unwrap();

        // Assert
        let system = message_text(&state.context.messages()[0]);
        assert!(
            system.contains(
                &state
                    .config()
                    .settings
                    .prompts
                    .agent_tools
                    .results_wake_guidance
            )
        );
    }

    #[test]
    fn reconfigure_adopts_updated_subagent_limits_in_prompt_and_tool_catalog() {
        let mut initial = config();
        initial.settings.tools.subagents = serde_json::from_value(json!({
            "mode": "enabled",
            "concurrent_child_turn_limit": 2,
            "max_depth": 1,
            "current_depth": 0,
        }))
        .unwrap();
        let state = advance(
            initial_state(initial).unwrap(),
            user_message("hello", UserMessageMode::Queue),
        )
        .unwrap()
        .state;
        let mut settings = state.config().settings.clone();
        settings.tools.subagents = serde_json::from_value(json!({
            "mode": "enabled",
            "concurrent_child_turn_limit": 6,
            "max_depth": 2,
            "current_depth": 0,
        }))
        .unwrap();

        let state = reconfigure(
            state,
            HarnessConfigUpdate {
                settings: Some(settings),
                ..HarnessConfigUpdate::default()
            },
        )
        .unwrap();

        let system = message_text(&state.context.messages()[0]);
        assert!(system.contains("Limit on concurrent subagents in this Session Tree: 6."));
        assert!(system.contains(
            "Subagent depth limit below '/root': 2. Subagents at depth 2 below '/root' cannot start subagents of their own."
        ));
        assert!(!system.contains("Limit on concurrent subagents in this Session Tree: 2."));
        let spawn_details =
            state
                .resolved_tools()
                .search(crate::core::features::tool_discovery::SearchRequest {
                    mode: crate::core::features::tool_discovery::SearchMode::Details,
                    functions: vec!["agents.spawn".to_string()],
                    ..Default::default()
                });
        assert!(spawn_details.contains("Limit on concurrent subagents in this Session Tree: 6."));
        assert!(spawn_details.contains(
            "Subagent depth limit below '/root': 2. Subagents at depth 2 below '/root' cannot start subagents of their own."
        ));
        assert!(!spawn_details.contains("Limit on concurrent subagents in this Session Tree: 2."));
    }

    #[test]
    fn reconfigure_rejects_an_operation_limit_below_the_effect_limit_without_mutation() {
        let state = started();
        let before = state.clone();
        let mut settings = before.config().settings.clone();
        settings.tools.programmatic.max_effects = 64;
        settings.tools.programmatic.max_operations = 63;

        let error = reconfigure(
            state,
            HarnessConfigUpdate {
                settings: Some(settings),
                ..HarnessConfigUpdate::default()
            },
        )
        .unwrap_err();

        assert_eq!(
            error.detail(),
            "settings.tools.programmatic.max_operations must be greater than or equal to settings.tools.programmatic.max_effects"
        );
        assert_eq!(before.config().settings.tools.programmatic.max_effects, 128);
        assert_eq!(
            before.config().settings.tools.programmatic.max_operations,
            1024
        );
    }
}
