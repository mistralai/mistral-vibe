use std::collections::BTreeSet;
use std::sync::Arc;

use crate::core::capabilities::HookBindingIndex;
use crate::core::compiled_config::CompiledConfig;
use crate::core::config::HarnessConfig;
use crate::core::error::CoreError;
use crate::core::features::compaction::{
    EstimateCorrection, ExactRequestTokens, PendingCompaction,
};
use crate::core::features::notifications::Notification;
use crate::core::features::repeated_tool_failure::{ProgramCalls, ProgramLimit};
use crate::core::features::usage::{CommittedTokenUsage, TokenTotal};
use crate::core::hooks::HookPoint;
use crate::core::hooks::HookToolKey;
use crate::core::model_context::ModelContext;
use crate::core::pending_input::{Acceptance, PendingInput};
use crate::core::prompt::generated_system_prompt;
use crate::core::step_protocol::{
    Action, CompletionActionKind, FilesystemOperation, ModelInputUpdate, ModelMessageUpdate,
    ModelToolCatalogUpdate,
};
use crate::core::step_protocol::{
    CommandState, PendingActionInspection, PendingFilesystemOperationInspection, SessionStatus,
    Turn,
};
use crate::core::step_protocol::{DeterminismContext, Observation, Outcome};
use crate::core::tools::context::ToolContext;
use crate::core::tools::execution::ToolBatch;
use crate::core::tools::resolved::ResolvedTools;
use crate::core::turn::PendingLifecycleHook;
use crate::core::turn::TurnOutcome;
use crate::core::wire::content::ContentBlock;
use crate::core::wire::message::{Message, StoredMessage, UnknownFields};
use crate::core::wire::user_message::OutputType;

/// Private Core state.
///
/// Commands are applied to a cloned candidate state. The candidate replaces the
/// live session only after the full transition succeeds, so rejected commands
/// cannot leave partial mutation behind. The compiled configuration changes
/// only on reconfiguration, so it is shared rather than copied into each
/// candidate.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct HarnessState {
    pub(crate) compiled: Arc<CompiledConfig>,
    pub context: ModelContext,
    pub compaction_count: u64,
    /// Fields a newer build wrote on the checkpoint root, written back as they were (ADR 0044).
    pub(crate) unknown: crate::core::wire::message::UnknownFields,
    /// The provider-reported context size (input + output tokens) of the
    /// most recent agent completion, when the provider reported usage.
    ///
    /// The serialized-bytes estimate under-counts for tokenizers that pack
    /// more tokens per byte than the fixed ratio assumes, so the automatic
    /// compaction trigger also consults this actual measurement. Cleared
    /// when compaction replaces the live context, since the reported size
    /// then predates the replacement; the next completion re-establishes it.
    /// A failed or interrupted compaction keeps it, so the over-budget
    /// signal survives to the next turn.
    pub last_reported_context_tokens: Option<u64>,
    /// How much larger the provider counts a request than Core's estimate:
    /// every estimate the compaction check makes is multiplied by it. See
    /// [`EstimateCorrection`].
    pub estimate_correction: EstimateCorrection,
    /// An exact count of the next agent request's input tokens, when a
    /// Runtime counted it before sending. The check uses it in place of the
    /// estimate while it still describes the context. Not checkpointed: it
    /// holds for one request only.
    pub exact_request_tokens: Option<ExactRequestTokens>,
    /// Set when compaction rebuilds the history, cleared by the next accepted
    /// agent reply. A refusal as too long while it is set ends the turn
    /// instead of compacting again.
    pub rebuilt_since_reply: bool,
    /// Tokens of the replies committed to the context and of successful
    /// compactions. `None` until a committed call reports usage.
    pub committed_token_usage: Option<TokenTotal>,
    /// Tokens of the current or latest Turn's committed replies and of the
    /// automatic compactions inside it. `None` from the start of a Turn until
    /// one of its committed calls reports usage.
    pub turn_token_usage: Option<TokenTotal>,
    pub turn: TurnState,
    /// The last turn to reach a terminal state.
    ///
    /// Session history rather than turn state: it survives a new turn starting
    /// and a context injection resetting the session to idle, which is why it
    /// does not live inside [`TurnState`].
    pub last_finished_turn_id: Option<String>,
    /// Steering, notifications, and context that arrived after either, admitted
    /// but not yet in model context, in admission order.
    pub pending_input: PendingInput,
    pub(crate) tool_catalog: ToolCatalogLedger,
}

#[derive(Clone, Debug, Default)]
pub(crate) struct ToolCatalogLedger {
    pub(crate) revision: u64,
    changed: bool,
}

impl ToolCatalogLedger {
    /// The revision, unless the catalog changed since it was committed.
    pub(crate) fn committed_revision(&self) -> Option<u64> {
        (!self.changed).then_some(self.revision)
    }
}

// Model-input revisions are disposable transport bookkeeping. They do not
// participate in semantic state equality or checkpoint compatibility.
impl PartialEq for ToolCatalogLedger {
    fn eq(&self, _other: &Self) -> bool {
        true
    }
}

pub(crate) struct StateInspection {
    pub(crate) has_pending_model_input: bool,
    pub(crate) status: SessionStatus,
    pub(crate) active_turn_id: Option<String>,
    pub(crate) last_turn_id: Option<String>,
    pub(crate) pending_actions: Vec<PendingActionInspection>,
    pub(crate) message_count: usize,
    pub(crate) token_usage: Option<CommittedTokenUsage>,
    pub(crate) context_tokens: Option<u64>,
    pub(crate) turn_token_usage: Option<CommittedTokenUsage>,
}

impl HarnessState {
    pub(crate) fn config(&self) -> &HarnessConfig {
        self.compiled.config()
    }

    pub(crate) fn resolved_tools(&self) -> &ResolvedTools {
        self.compiled.resolved_tools()
    }

    pub(crate) fn hook_binding_index(&self) -> &HookBindingIndex {
        self.compiled.hook_binding_index()
    }

    pub(crate) fn tool_context(&self) -> Result<ToolContext<'_>, CoreError> {
        let active = self.require_active()?;
        Ok(ToolContext::new(
            self.resolved_tools(),
            self.hook_binding_index(),
            active.turn_id.as_str(),
            self.context.message_count(),
            self.config().settings.tools.permissions.as_ref(),
            self.program_limit(active),
            &active.connector_guidance_shown,
        ))
    }

    pub(crate) fn program_limit<'a>(&'a self, active: &'a ActiveTurn) -> Option<ProgramLimit<'a>> {
        self.config()
            .settings
            .turn
            .max_identical_tool_failures
            .map(|limit| ProgramLimit::new(&self.context, &active.program_calls, limit))
    }

    pub(crate) fn receive_notification(
        &mut self,
        notification: Notification,
    ) -> Result<Outcome, CoreError> {
        let turn_id = self.active_turn_id().map(str::to_string);
        let acceptance = self.pending_input.accept_notification(
            notification.clone(),
            &self.compiled.config().settings.context.notifications,
        )?;
        if matches!(acceptance, Acceptance::Duplicate) {
            return Ok(Outcome::quiet());
        }
        let mut outcome = Outcome::quiet();
        outcome.observe(Observation::NotificationReceived {
            turn_id,
            notification,
        });
        Ok(outcome)
    }

    pub(crate) fn mark_model_input_ready(&mut self) -> Result<(), CoreError> {
        self.require_active_mut()?.mark_model_input_ready();
        Ok(())
    }

    /// Steering and notifications, the input that keeps a finishing turn running.
    pub(crate) fn has_pending_turn_input(&self) -> bool {
        !self.pending_input.is_empty()
    }

    /// Everything admitted but not yet in the model context. Unlike turn input, it includes
    /// context, which wakes a wait but never extends a turn.
    pub(crate) fn has_pending_model_input(&self) -> bool {
        self.has_pending_turn_input()
            || self
                .active()
                .is_some_and(|active| !active.pending_context.is_empty())
    }

    /// The user and context messages admitted to the active Turn but not yet in the model
    /// context, in the order Core will commit them: the context waiting alone, then the
    /// steering queue. Notifications are left out. Empty when no Turn is active.
    pub(crate) fn pending_model_input(&self) -> Vec<Message> {
        let Some(active) = self.active() else {
            return Vec::new();
        };
        active
            .pending_context
            .iter()
            .chain(self.pending_input.steering())
            .map(|stored| stored.message.clone())
            .collect()
    }

    /// Holds steering until the turn's next model input.
    ///
    /// Steering taken while the pre-agent hook decides joins the turn's input after the
    /// user message the hook passes on, as steering taken later does.
    pub(crate) fn defer_steer(&mut self, message: StoredMessage) -> Result<(), CoreError> {
        self.require_active()?;
        self.pending_input.push_steering(message);
        Ok(())
    }

    /// Context waits alone for the next model-safe boundary and never extends the turn. Once the
    /// turn's user message is committed, context after pending steering or a notification joins
    /// the pending input queue as steering does, so it stays after them. Alone, it comes before
    /// any later steer or notification, since Core commits it first. Context sent while the
    /// pre-agent hook runs always waits alone: it follows the notifications held for the turn and
    /// precedes the turn's user message.
    pub(crate) fn defer_context(&mut self, message: StoredMessage) -> Result<(), CoreError> {
        let queue_is_empty = self.pending_input.is_empty();
        let active = self.require_active_mut()?;
        if active.is_awaiting_pre_agent_hook() || queue_is_empty {
            active.pending_context.push(message);
        } else {
            self.pending_input.push_steering(message);
        }
        Ok(())
    }

    /// Pending context for a request that commits no steering. While steering waits, the context
    /// stays held: a Runtime sends the context attached to a steer just before it, so it joins
    /// the request that commits that steer, ahead of it.
    pub(crate) fn take_context_unless_steering_waits(
        &mut self,
    ) -> Result<Vec<StoredMessage>, CoreError> {
        if self.pending_input.has_steering() {
            return Ok(Vec::new());
        }
        Ok(std::mem::take(
            &mut self.require_active_mut()?.pending_context,
        ))
    }

    /// Seeds the system prompt when a session takes its first message.
    pub(crate) fn ensure_system_prompt(&mut self) {
        if self.context.is_empty() {
            self.context.push(self.generated_system_message());
        }
    }

    pub(crate) fn generated_system_message(&self) -> StoredMessage {
        StoredMessage::generated_system(Message::system_text(self.generated_system_prompt()))
    }

    pub(crate) fn generated_system_prompt(&self) -> String {
        generated_system_prompt(
            self.config(),
            self.resolved_tools().tool_group_inventory_prompt_section(),
        )
    }

    pub(crate) fn active(&self) -> Option<&ActiveTurn> {
        match &self.turn {
            TurnState::Active(active) => Some(active),
            TurnState::Idle { .. }
            | TurnState::PostCompaction(_)
            | TurnState::Compacting { .. }
            | TurnState::Terminal { .. } => None,
        }
    }

    pub(crate) fn active_mut(&mut self) -> Option<&mut ActiveTurn> {
        match &mut self.turn {
            TurnState::Active(active) => Some(active),
            TurnState::Idle { .. }
            | TurnState::PostCompaction(_)
            | TurnState::Compacting { .. }
            | TurnState::Terminal { .. } => None,
        }
    }

    /// The turn a command must correlate against, or an invariant error.
    ///
    /// Callers reach for this on paths that only run while a turn is active, so
    /// a `None` here is a Core bug rather than bad input.
    pub(crate) fn require_active(&self) -> Result<&ActiveTurn, CoreError> {
        self.active()
            .ok_or_else(|| CoreError::invariant("active phase is missing its turn identity"))
    }

    pub(crate) fn require_active_mut(&mut self) -> Result<&mut ActiveTurn, CoreError> {
        self.active_mut()
            .ok_or_else(|| CoreError::invariant("active phase is missing its turn identity"))
    }

    pub(crate) fn active_turn_id(&self) -> Option<&str> {
        self.active().map(|active| active.turn_id.as_str())
    }

    pub(crate) fn command_state(&self) -> CommandState {
        match self.turn {
            TurnState::Idle { .. } | TurnState::Terminal { .. } => CommandState::Idle,
            TurnState::PostCompaction(_) | TurnState::Compacting { .. } => CommandState::Compacting,
            TurnState::Active(_) => CommandState::Running,
        }
    }

    pub(crate) fn pending_action_ids(&self) -> Vec<String> {
        self.pending_actions()
            .into_iter()
            .map(|action| action.action_id().to_string())
            .collect()
    }

    pub(crate) fn pending_actions(&self) -> Vec<Action> {
        match &self.turn {
            TurnState::Idle { .. } | TurnState::Terminal { .. } => Vec::new(),
            TurnState::PostCompaction(hook) => vec![hook.action(None)],
            TurnState::Compacting { pending, .. } => vec![completion_action(
                self,
                pending.action_id().to_string(),
                None,
                pending.completion_action_kind(),
                0,
                None,
            )],
            TurnState::Active(active) => match &active.phase {
                ActivePhase::PostCompaction(hook) => vec![hook.action(Some(&active.turn_id))],
                ActivePhase::AwaitingCompletion { action_id, .. } => vec![completion_action(
                    self,
                    action_id.clone(),
                    Some(active.turn_id.clone()),
                    CompletionActionKind::Agent,
                    active.iterations,
                    active.output_type.clone(),
                )],
                ActivePhase::AwaitingCompaction { pending, .. } => vec![completion_action(
                    self,
                    pending.action_id().to_string(),
                    Some(active.turn_id.clone()),
                    pending.completion_action_kind(),
                    active.iterations,
                    // A compaction summary answers in its own text envelope.
                    None,
                )],
                ActivePhase::AwaitingHook { pending, .. } => {
                    vec![pending.action(&active.turn_id)]
                }
                ActivePhase::AwaitingToolBatch { batch, .. } => {
                    batch.pending_actions(&active.turn_id)
                }
            },
        }
    }

    pub(crate) fn pending_compaction(&self) -> Option<&PendingCompaction> {
        match &self.turn {
            TurnState::Compacting { pending, .. } => Some(pending),
            TurnState::Active(ActiveTurn {
                phase: ActivePhase::AwaitingCompaction { pending, .. },
                ..
            }) => Some(pending),
            TurnState::PostCompaction(_)
            | TurnState::Idle { .. }
            | TurnState::Active(_)
            | TurnState::Terminal { .. } => None,
        }
    }

    pub(crate) fn pending_compaction_mut(&mut self) -> Option<&mut PendingCompaction> {
        match &mut self.turn {
            TurnState::Compacting { pending, .. } => Some(pending),
            TurnState::Active(ActiveTurn {
                phase: ActivePhase::AwaitingCompaction { pending, .. },
                ..
            }) => Some(pending),
            TurnState::PostCompaction(_)
            | TurnState::Idle { .. }
            | TurnState::Active(_)
            | TurnState::Terminal { .. } => None,
        }
    }

    pub(crate) fn pending_tool_call_matches(&self, action_id: &str, call_id: &str) -> bool {
        self.pending_tool_call_id(action_id).as_deref() == Some(call_id)
    }

    pub(crate) fn pending_completion(&self, received_action_id: &str) -> Result<Action, CoreError> {
        let pending_actions = self.pending_actions();
        let pending_action_ids = pending_actions
            .iter()
            .map(|action| action.action_id().to_string())
            .collect::<Vec<_>>();
        if !pending_action_ids
            .iter()
            .any(|action_id| action_id == received_action_id)
        {
            return Err(CoreError::invalid_correlation(
                received_action_id,
                pending_action_ids,
            ));
        }
        pending_actions
            .into_iter()
            .find(|action| {
                action.action_id() == received_action_id
                    && matches!(action, Action::Completion { .. })
            })
            .ok_or_else(|| CoreError::invalid_state(self.command_state()))
    }

    pub(crate) fn pending_tool_call_id(&self, action_id: &str) -> Option<String> {
        self.pending_actions()
            .into_iter()
            .find_map(|action| match action {
                Action::RuntimeBuiltinTool {
                    effect_id,
                    operation_id,
                    ..
                }
                | Action::ProvidedTool {
                    effect_id,
                    operation_id,
                    ..
                } if effect_id == action_id => Some(operation_id),
                Action::Completion { .. }
                | Action::Approval { .. }
                | Action::Hook { .. }
                | Action::RuntimeBuiltinTool { .. }
                | Action::ProvidedTool { .. }
                | Action::Filesystem { .. } => None,
            })
    }

    pub(crate) fn is_idempotent_late_interrupt(&self, expected_turn_id: &str) -> bool {
        self.active().is_none() && self.last_finished_turn_id.as_deref() == Some(expected_turn_id)
    }

    pub(crate) fn mark_tool_catalog_changed(&mut self) {
        self.tool_catalog.changed = true;
    }

    pub(crate) fn commit_model_input_changes(&mut self) -> Result<(), CoreError> {
        self.context.commit_revision()?;
        if self.tool_catalog.changed {
            self.tool_catalog.revision =
                self.tool_catalog.revision.checked_add(1).ok_or_else(|| {
                    CoreError::invalid_command("model tool catalog revision overflowed")
                })?;
            self.tool_catalog.changed = false;
        }
        Ok(())
    }

    pub(crate) fn inspection(&self) -> StateInspection {
        let status = match &self.turn {
            TurnState::Idle { .. } => SessionStatus::Idle,
            TurnState::PostCompaction(_) | TurnState::Compacting { .. } => {
                SessionStatus::Compacting
            }
            TurnState::Active(_) => SessionStatus::Running,
            TurnState::Terminal { outcome, .. } => match outcome {
                TurnOutcome::Failed { .. } => SessionStatus::Failed,
                TurnOutcome::Completed { .. }
                | TurnOutcome::Rejected { .. }
                | TurnOutcome::Interrupted { .. } => SessionStatus::Completed,
            },
        };
        let pending_actions = self
            .pending_actions()
            .into_iter()
            .map(|action| match action {
                Action::Approval {
                    effect_id,
                    call_id,
                    grant_key,
                    ..
                } => PendingActionInspection::Approval {
                    action_id: effect_id,
                    call_id,
                    grant_key,
                },
                Action::Completion {
                    effect_id, kind, ..
                } => PendingActionInspection::Completion {
                    purpose: kind.purpose(),
                    action_id: effect_id,
                },
                Action::RuntimeBuiltinTool {
                    effect_id,
                    operation_id,
                    call,
                    ..
                } => PendingActionInspection::RuntimeBuiltinToolCall {
                    action_id: effect_id,
                    call_id: operation_id,
                    name: call.name,
                },
                Action::ProvidedTool {
                    effect_id,
                    operation_id,
                    call,
                    ..
                } => PendingActionInspection::ProvidedToolCall {
                    action_id: effect_id,
                    call_id: operation_id,
                    group_name: call.group_name,
                    tool_name: call.tool_name,
                },
                Action::Hook {
                    effect_id,
                    hook_binding_ids,
                    call,
                    ..
                } => PendingActionInspection::HookCall {
                    action_id: effect_id,
                    hook: call.point(),
                    hook_binding_ids,
                },
                Action::Filesystem {
                    effect_id,
                    operation: FilesystemOperation::Write { workspace_path, .. },
                    ..
                } => PendingActionInspection::Filesystem {
                    action_id: effect_id,
                    operation: PendingFilesystemOperationInspection::Write { workspace_path },
                },
            })
            .collect();
        StateInspection {
            has_pending_model_input: self.has_pending_model_input(),
            status,
            active_turn_id: self.active_turn_id().map(str::to_string),
            last_turn_id: self.last_finished_turn_id.clone(),
            pending_actions,
            message_count: self.context.message_count(),
            token_usage: self
                .committed_token_usage
                .as_ref()
                .map(|total| total.counts),
            context_tokens: self.last_reported_context_tokens,
            turn_token_usage: self.turn_token_usage.as_ref().map(|total| total.counts),
        }
    }

    pub(crate) fn turn_view(&self) -> Result<Turn, CoreError> {
        if !self.pending_actions().is_empty() {
            return match &self.turn {
                TurnState::Active(active) => Ok(Turn::Running {
                    turn_id: active.turn_id.clone(),
                }),
                TurnState::PostCompaction(hook) => Ok(Turn::Compacting {
                    trigger: hook.input.trigger,
                }),
                TurnState::Compacting { pending, .. } => Ok(Turn::Compacting {
                    trigger: pending.trigger(),
                }),
                TurnState::Idle { .. } | TurnState::Terminal { .. } => Err(CoreError::invariant(
                    "session has pending actions but no pending turn state",
                )),
            };
        }
        Ok(match &self.turn {
            TurnState::Idle { .. } => Turn::Idle,
            TurnState::PostCompaction(hook) => Turn::Compacting {
                trigger: hook.input.trigger,
            },
            TurnState::Compacting { pending, .. } => Turn::Compacting {
                trigger: pending.trigger(),
            },
            TurnState::Active(active) => Turn::Running {
                turn_id: active.turn_id.clone(),
            },
            TurnState::Terminal {
                turn_id, outcome, ..
            } => terminal_turn(turn_id.clone(), outcome.clone()),
        })
    }

    /// Moves the active turn to a terminal outcome.
    ///
    /// Steering accepted for the turn is a real user message that clients have
    /// already shown. A turn that ends before its next model call -- an
    /// interruption, a failure, or the iteration cap -- would otherwise drop it
    /// with the active turn, leaving the user looking at a message the model
    /// never received. Committing any undelivered user steering (and context
    /// before it) to the ended turn keeps model context consistent with user
    /// history, while trailing undelivered context waits ahead of the next turn
    /// so its pre-agent hook and idle context turns see it.
    ///
    /// A turn that ends while its pre-agent hook decides never committed its own
    /// user message, so the steering it took ends with that message while its
    /// pending context still waits ahead of the next turn.
    pub(crate) fn finish_turn(&mut self, outcome: TurnOutcome) -> Result<String, CoreError> {
        let turn_id = match std::mem::replace(&mut self.turn, TurnState::idle()) {
            TurnState::Active(mut active) => {
                let awaiting_hook = active.is_awaiting_pre_agent_hook();
                let mut trailing_context = std::mem::take(&mut active.pending_context);
                let steering = self.pending_input.take_steering();
                if !awaiting_hook {
                    trailing_context.extend(steering);
                    if let Some(last_visible) = trailing_context
                        .iter()
                        .rposition(|message| !message.is_injected())
                    {
                        self.context
                            .extend_current_turn(trailing_context.drain(..=last_visible));
                    }
                }
                if !trailing_context.is_empty() {
                    self.ensure_system_prompt();
                    for message in trailing_context {
                        self.context.push_before_next_turn(message)?;
                    }
                }
                active.turn_id
            }
            restored => {
                self.turn = restored;
                return Err(CoreError::invariant(
                    "cannot finish a session without an active turn",
                ));
            }
        };
        self.context.end_turn_input();
        self.last_finished_turn_id = Some(turn_id.clone());
        self.turn = TurnState::Terminal {
            unknown: Default::default(),
            turn_id: turn_id.clone(),
            outcome,
        };
        Ok(turn_id)
    }
}

fn terminal_turn(turn_id: String, outcome: TurnOutcome) -> Turn {
    match outcome {
        TurnOutcome::Completed { output, .. } => Turn::Completed { turn_id, output },
        TurnOutcome::Rejected { reason, .. } => Turn::Completed {
            turn_id,
            output: vec![ContentBlock::text(reason)],
        },
        TurnOutcome::Failed { error, .. } => Turn::Failed { turn_id, error },
        TurnOutcome::Interrupted { reason, .. } => Turn::Interrupted { turn_id, reason },
    }
}

fn completion_action(
    state: &HarnessState,
    action_id: String,
    turn_id: Option<String>,
    kind: CompletionActionKind,
    iteration: u32,
    output_type: Option<OutputType>,
) -> Action {
    Action::Completion {
        effect_id: action_id,
        turn_id,
        kind,
        iteration,
        output_type,
        max_iterations: state.config().settings.turn.max_iterations,
        model_input: ModelInputUpdate {
            messages: ModelMessageUpdate::Append {
                base_revision: 0,
                revision: 0,
                messages: Vec::new(),
            },
            tool_catalog: ModelToolCatalogUpdate::Keep { revision: 0 },
        },
    }
}

/// Where the session is in the turn lifecycle.
///
/// This replaces a `Phase` enum that sat beside five independent `Option`s and
/// three phase-dependent `Vec`s. States like "active but missing a turn id", or
/// "completed with both an output and a rejection reason", are no longer
/// representable.
#[derive(Clone, Debug, PartialEq)]
#[allow(clippy::large_enum_variant)] // One state per Session; boxing would only add indirection.
pub(crate) enum TurnState {
    PostCompaction(Box<crate::core::hooks::PendingPostCompaction>),
    Idle {
        unknown: UnknownFields,
    },
    Compacting {
        pending: PendingCompaction,
        unknown: UnknownFields,
    },
    Active(ActiveTurn),
    Terminal {
        turn_id: String,
        outcome: TurnOutcome,
        unknown: UnknownFields,
    },
}

impl TurnState {
    /// An idle Session's turn state, with no keys beyond its tag.
    pub(crate) fn idle() -> Self {
        Self::Idle {
            unknown: UnknownFields::new(),
        }
    }

    /// Leaves the Session idle. An idle turn stays as it is, with the fields a newer build
    /// saved on it (ADR 0044).
    pub(crate) fn become_idle(&mut self) {
        if !matches!(self, Self::Idle { .. }) {
            *self = Self::idle();
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ActiveTurn {
    pub turn_id: String,
    pub iterations: u32,
    pub phase: ActivePhase,
    /// Model-only context received during this turn, held until the next
    /// model-safe boundary. Context received after pending steering or a
    /// notification waits in the Session's pending input queue instead, so it
    /// stays after them. Unlike steering, it never extends the turn on its own.
    pub pending_context: Vec<StoredMessage>,
    /// A model-valid assistant or tool-result boundary has been committed, so
    /// pending input may be included in the next agent completion Action.
    pub model_input_ready: bool,
    /// Agent completions this turn discarded because they reached the output
    /// token limit; bounded by `settings.turn.output_limit_recovery`.
    pub output_limit_retries: u32,
    /// Agent completions discarded in a row because their text held a tool
    /// call written as text; reset when a completion is accepted. Not saved in
    /// the checkpoint: a restored turn starts it again.
    pub text_tool_call_retries: u32,
    /// The JSON Schema this Turn's answer must match, from the message that
    /// started it. Every agent completion of this Turn, and only of this Turn,
    /// asks for it.
    pub output_type: Option<OutputType>,
    /// Keys a newer build wrote on the `output_type` object; they travel with it.
    pub output_type_unknown: UnknownFields,
    /// User steering messages this turn added to the model context, not counting
    /// context messages. They follow the turn's input, so a checkpoint whose model
    /// context does not record the input finds it before them.
    pub delivered_steering: u32,
    /// A compaction during this turn showed one of the turn's messages (its input,
    /// steering, replies or tool results) only in its reduced view, so the input,
    /// or the replies that keep it, may no longer be messages of their own.
    pub input_reduced: bool,
    /// Failing calls of this turn's programs that the identical-failure count still reads.
    pub program_calls: Vec<ProgramCalls>,
    /// Keys a newer build wrote on the Active object itself; they travel with it.
    pub unknown: UnknownFields,
    /// Keys a newer build wrote on the `queued` object. An empty queue keeps them.
    pub queued_unknown: UnknownFields,
    /// The connectors whose guidance a tool search of this turn printed; later searches of the
    /// turn leave it out. At most one entry per connector, saved in the checkpoint, and cleared
    /// when a compaction rebuilds the history. Entries are connector names, so when a capability
    /// refresh changes a printed connector's guidance during the turn, the model keeps the earlier
    /// text until the turn ends.
    pub connector_guidance_shown: BTreeSet<String>,
}

/// What the Runtime is currently waiting on for the active turn.
///
/// The shared `Awaiting` prefix is the point: every variant names something the
/// Core has handed out and is blocked on, which is what distinguishes an active
/// turn from a terminal one.
#[allow(clippy::enum_variant_names)]
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum ActivePhase {
    PostCompaction(Box<crate::core::hooks::PendingPostCompaction>),
    AwaitingCompletion {
        action_id: String,
        unknown: UnknownFields,
    },
    AwaitingCompaction {
        pending: PendingCompaction,
        unknown: UnknownFields,
    },
    AwaitingToolBatch {
        batch: ToolBatch,
        unknown: UnknownFields,
    },
    AwaitingHook {
        pending: PendingLifecycleHook,
        unknown: UnknownFields,
    },
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) enum InterruptionResolution {
    Compacted(Box<crate::core::features::compaction::AcceptedCompaction>),
    Quiet,
    DiscardCompletion { action_id: String },
    CommitToolMessages { messages: Vec<Message> },
}

impl ActiveTurn {
    /// Whether the pre-agent hook has not yet committed the turn's user message.
    pub(crate) fn is_awaiting_pre_agent_hook(&self) -> bool {
        matches!(
            &self.phase,
            ActivePhase::AwaitingHook {
                pending: PendingLifecycleHook::PreAgentTurn { .. },
                ..
            }
        )
    }

    pub(crate) fn mark_model_input_ready(&mut self) {
        self.model_input_ready = true;
    }

    pub(crate) fn take_model_input_ready(&mut self) -> bool {
        std::mem::replace(&mut self.model_input_ready, false)
    }
}

impl ActivePhase {
    pub(crate) fn interrupt(
        &self,
        tools: &ToolContext<'_>,
        interruption_message: &str,
        determinism: DeterminismContext,
    ) -> Result<InterruptionResolution, CoreError> {
        match self {
            Self::AwaitingCompletion { action_id, .. } => {
                Ok(InterruptionResolution::DiscardCompletion {
                    action_id: action_id.clone(),
                })
            }
            Self::PostCompaction(hook) => {
                Ok(InterruptionResolution::Compacted(Box::new(hook.accepted())))
            }
            Self::AwaitingCompaction { .. } => Ok(InterruptionResolution::Quiet),
            Self::AwaitingToolBatch { batch, .. } => {
                Ok(InterruptionResolution::CommitToolMessages {
                    messages: batch.interrupted_messages(
                        tools,
                        interruption_message,
                        determinism,
                    )?,
                })
            }
            Self::AwaitingHook { pending, .. } => {
                match pending.interrupted_completion_action_id() {
                    Some(action_id) => Ok(InterruptionResolution::DiscardCompletion {
                        action_id: action_id.to_string(),
                    }),
                    None => Ok(InterruptionResolution::Quiet),
                }
            }
        }
    }
}

pub(crate) fn hook_binding_ids(
    state: &HarnessState,
    point: HookPoint,
    tool_key: Option<&HookToolKey>,
) -> Vec<String> {
    state.hook_binding_index().select(point, tool_key)
}
