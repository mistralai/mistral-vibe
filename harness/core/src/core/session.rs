use std::sync::Arc;

use crate::core::checkpoint::Checkpoint;
use crate::core::config::{ContextSettings, HarnessConfig};
use crate::core::conversation::ConversationSeed;
use crate::core::error::{CoreError, RestoreError};
use crate::core::features::compaction::{CompactionBudgets, CompactionImageOmission};
use crate::core::features::programmatic_tool_calling::{ApplyClock, HostStepClock, RoundClock};
use crate::core::features::usage::CommittedTokenUsage;
#[cfg(any(test, feature = "python-binding"))]
use crate::core::older_images::images_held;
use crate::core::state::{ActivePhase, ActiveTurn, HarnessState, StateInspection, TurnState};
use crate::core::step_protocol::Action;
use crate::core::step_protocol::{
    HarnessApplyResult, HarnessCommand, HarnessCommandRejection, HarnessInput, Inspection,
    OUTPUT_TYPE_MISMATCH_CODE, STEP_PROTOCOL_VERSION, SessionTransition, coded_invalid_command,
    invalid_command, invalid_configuration,
};
use crate::core::wire::message::{Message, StoredMessage};
use crate::core::{advance_in_place, initial_state_with_history};

mod delivery;

use delivery::{CompactionInputSource, ModelInputSource, PreparedInput, StepDelivery};

#[derive(Clone)]
pub(crate) struct HarnessSession {
    state: HarnessState,
    delivery: StepDelivery,
    /// The Host step the last input belonged to, for the shared round
    /// deadline under `max_round_ms`. Not checkpointed: a restored or rebuilt
    /// Session starts with none. Each rebuild in the middle of a Host step (a
    /// restore, or the Runtime's rollback, which rebuilds Core for each command
    /// it refuses) starts that step's deadline afresh, so the step's rounds can
    /// run for up to one more limit per rebuild.
    host_step: HostStepClock,
    /// The clock program round deadlines are measured on: the system's clock
    /// (in Core's own tests, a manual clock no one advances).
    round_clock: RoundClock,
}

impl HarnessSession {
    #[cfg(test)]
    pub(crate) fn create(config: HarnessConfig) -> Result<Self, String> {
        Self::create_with_history(config, Vec::new())
    }

    #[cfg(any(test, feature = "benchmark"))]
    pub(crate) fn create_with_history(
        config: HarnessConfig,
        initial_history: Vec<Message>,
    ) -> Result<Self, String> {
        Self::create_with_conversation(config, initial_history, None, None)
            .map_err(|error| error.to_string())
    }

    /// Creates a Session from `initial_history` or from a `conversation` seed.
    ///
    /// A seeded Session must be able to carry its conversation under its own
    /// model facts and compaction model window, by the rules a model switch
    /// applies: a seed the first Turn could not compact to fit is refused with
    /// `ContextDoesNotFit`.
    ///
    /// `token_usage`, when given, is the usage the Session committed before
    /// this Core, such as one a Runtime kept for a Session it continues. The
    /// Session total starts from it; the Turn total and the context size start
    /// absent, since no reply of this Core has measured them yet.
    pub(crate) fn create_with_conversation(
        config: HarnessConfig,
        initial_history: Vec<Message>,
        conversation: Option<ConversationSeed>,
        token_usage: Option<CommittedTokenUsage>,
    ) -> Result<Self, RestoreError> {
        if conversation.is_some() && !initial_history.is_empty() {
            return Err(RestoreError::Invalid(
                "initial history and conversation seed cannot both be supplied".into(),
            ));
        }
        let waiting = conversation
            .as_ref()
            .map_or(0, ConversationSeed::waiting_notes);
        let imported = conversation.map(ConversationSeed::import).transpose()?;
        let initial_history = imported.as_ref().map_or(initial_history, |messages| {
            messages.iter().map(|item| item.message.clone()).collect()
        });
        let mut state = initial_state_with_history(config, initial_history)?;
        state.committed_token_usage = token_usage.map(Into::into);
        if let Some(imported) = imported {
            let mut messages = state.context.messages().to_vec();
            messages.retain(StoredMessage::is_generated_system);
            messages.extend(imported);
            state.context = crate::core::model_context::ModelContext::new(messages);
            state
                .context
                .restore_waiting_context(waiting)
                .map_err(RestoreError::Invalid)?;
            crate::core::validate_seeded_create(
                state.config(),
                state.resolved_tools(),
                state.context.messages(),
                crate::core::features::compaction::RequestMeasurements::of(&state),
            )?;
        }
        Ok(Self::from_state(state))
    }

    pub(crate) fn export_conversation(
        &self,
        context: crate::core::SpawnContext,
    ) -> Result<ConversationSeed, String> {
        let finished_results = match &self.state.turn {
            TurnState::Active(ActiveTurn {
                phase: ActivePhase::AwaitingToolBatch { batch, .. },
                ..
            }) => batch.completed_messages(),
            _ => Vec::new(),
        };
        crate::core::conversation::export(
            self.state.context.messages(),
            context,
            &finished_results,
            &self
                .state
                .config()
                .settings
                .prompts
                .agent_messages
                .inherited_pending_call,
        )
    }

    /// Rewinds the idle conversation in place to just before a user message, as `cut` places
    /// it. Everything else Core holds stays: system messages, instructions notes and their
    /// keys, and the Session's counters. The next model input replaces the whole conversation.
    pub(crate) fn rewind_conversation(
        &mut self,
        cut: crate::core::conversation::ConversationCut,
    ) -> Result<(), String> {
        if !matches!(
            self.state.turn,
            TurnState::Idle { .. } | TurnState::Terminal { .. }
        ) || !self.state.pending_input.is_empty()
        {
            return Err("Core rewinds only an idle conversation".to_string());
        }
        let mut messages = crate::core::conversation::rewound(self.state.context.messages(), cut)?;
        // A new Session holds no system prompt before its first message: neither does one
        // rewound to it.
        if messages.iter().all(StoredMessage::is_generated_system) {
            messages.clear();
        }
        self.state.context.replace_messages(messages);
        // The Turn that ended is gone with the conversation it ended.
        self.state.turn.become_idle();
        // Both describe the longer conversation the rewind removed.
        self.state.last_reported_context_tokens = None;
        self.state.exact_request_tokens = None;
        self.delivery = StepDelivery::resumed(self.delivery.last_input_id())?;
        Ok(())
    }

    /// Replaces the bytes of each image in the conversation with a note, oldest first, keeping
    /// the newest `keep_latest`, for a Runtime whose saved state is over its host's size limit.
    /// The running Turn's input and the context waiting for the next Turn keep theirs. The
    /// images are chosen once, on the conversation: a compaction in progress drops the same
    /// ones from the history it summarizes, its request refitted, so both keep the same images.
    /// Returns how many images it replaced in all; the next model input then replaces the
    /// whole conversation. If refitting the compaction returns an error or no request fits, it
    /// changes nothing; the latter returns zero.
    pub(crate) fn omit_older_images(&mut self, keep_latest: usize) -> Result<usize, String> {
        let compiled = Arc::clone(&self.state.compiled);
        let budget = CompactionBudgets::from_settings(
            &compiled.config().settings.context,
            self.state.estimate_correction,
        )
        .request;
        let older = self.state.context.older_images(keep_latest);
        let refitted = match self.state.pending_compaction() {
            Some(pending) => pending
                .projection()
                .without_older_images(
                    &older,
                    self.state.context.messages(),
                    compiled.resolved_tools().top_level_tools(),
                    budget,
                    &compiled.config().settings.prompts.compaction,
                )
                .map_err(|error| {
                    format!("the pending compaction could not drop its older images: {error}")
                })?,
            None => CompactionImageOmission::Unchanged,
        };
        let mut omitted = 0;
        match refitted {
            CompactionImageOmission::Unchanged => {}
            CompactionImageOmission::TooLarge => return Ok(0),
            CompactionImageOmission::Refitted {
                projection,
                omitted: in_compaction,
            } => {
                if let Some(pending) = self.state.pending_compaction_mut() {
                    pending.replace_projection(projection);
                    self.state.context.mark_projection_replacement();
                    omitted += in_compaction;
                }
            }
        }
        omitted += self.state.context.omit_images_chosen(&older);
        if omitted > 0 {
            // Both describe the conversation that still held the images.
            self.state.last_reported_context_tokens = None;
            self.state.exact_request_tokens = None;
        }
        Ok(omitted)
    }

    /// How many images in the canonical conversation still hold their bytes. Images in a
    /// pending compaction's copies are not counted again, and source images hold no bytes.
    #[cfg(any(test, feature = "python-binding"))]
    pub(crate) fn held_image_count(&self) -> usize {
        self.state
            .context
            .messages()
            .iter()
            .map(|message| images_held(&message.message))
            .sum()
    }

    /// Restores like [`Self::restore_moved_from`], without a move.
    #[cfg(test)]
    pub(crate) fn restore(
        config: HarnessConfig,
        checkpoint: Checkpoint,
        resume_input_id: u64,
    ) -> Result<Self, String> {
        Self::restore_moved_from(config, checkpoint, resume_input_id, None)
            .map_err(|error| error.to_string())
    }

    /// Restores Core continuation state and resumes the Runtime's input sequence.
    ///
    /// The checkpoint carries no delivery state, so `resume_input_id` is the last
    /// input ID the Runtime durably accepted for this session. Zero starts a
    /// fresh sequence.
    ///
    /// A Runtime that restores a checkpoint under another configuration than the
    /// one it was taken under passes that one's context settings as `moved_from`:
    /// a move reads nothing else of it. The Session then moves by the rule a
    /// reconfiguration applies, before it fits any pending work: new model facts
    /// reset the estimate correction, and are refused when the next Turn could not
    /// carry the context under them.
    pub(crate) fn restore_moved_from(
        config: HarnessConfig,
        checkpoint: Checkpoint,
        resume_input_id: u64,
        moved_from: Option<&ContextSettings>,
    ) -> Result<Self, RestoreError> {
        Ok(Self {
            state: checkpoint.restore_moved_from(config, moved_from)?,
            delivery: StepDelivery::resumed(resume_input_id)?,
            host_step: HostStepClock::default(),
            round_clock: RoundClock::default(),
        })
    }

    fn from_state(state: HarnessState) -> Self {
        Self {
            state,
            delivery: StepDelivery::default(),
            host_step: HostStepClock::default(),
            round_clock: RoundClock::default(),
        }
    }

    /// Measures this Session's program round deadlines on `clock`, so a test
    /// decides when they pass.
    #[cfg(test)]
    pub(crate) fn use_round_clock(&mut self, clock: RoundClock) {
        self.round_clock = clock;
    }

    /// Applies one input, all or nothing.
    ///
    /// Under a round limit (`settings.tools.programmatic.max_round_ms`, which
    /// the Workflows host sets), an input with the determinism time of the
    /// input before it belongs to the same Host step, and its program rounds
    /// share that step's deadline: the Workflows host gives every input of one
    /// workflow activation the activation's time, and its workflow task bounds
    /// the whole activation, not each input. Two steps with the same time share
    /// it too; their rounds are then cut earlier, never let run longer.
    /// Without a round limit, rounds do not read the step's start: each gets
    /// the default limit from when it starts.
    pub(crate) fn apply(&mut self, input: HarnessInput) -> HarnessApplyResult {
        let now = self.round_clock.now();
        let _clock = ApplyClock::start_at(
            self.host_step.start(input.determinism.time_unix_ms, now),
            self.round_clock.clone(),
        );
        let mut candidate = self.clone();
        match candidate.apply_accepted(input) {
            Ok(transition) => {
                *self = candidate;
                HarnessApplyResult::Accepted {
                    transition: Box::new(transition),
                }
            }
            Err(rejection) => HarnessApplyResult::Rejected { rejection },
        }
    }

    fn apply_accepted(
        &mut self,
        input: HarnessInput,
    ) -> Result<SessionTransition, HarnessCommandRejection> {
        let state = &self.state;
        let prepared = self.delivery.prepare(input, |command| {
            crate::core::router::normalize_command(state, command);
        })?;
        let (receipt, command, determinism) = match prepared {
            PreparedInput::Replay(transition) => return Ok(transition),
            PreparedInput::Fresh {
                receipt,
                command,
                determinism,
            } => (receipt, command, determinism),
        };
        let command_type = command.command_type();

        let result = match command {
            HarnessCommand::CompletionModelInputResyncRequested { action_id } => {
                let action = self.current_completion_action(&action_id)?;
                let turn = self.state.turn_view().map_err(|error| {
                    core_rejection(error, "completion_model_input_resync_requested")
                })?;
                let settings = &self.state.config().settings;
                let source = ModelInputSource {
                    context: &self.state.context,
                    compaction: self.state.pending_compaction().map(|pending| {
                        CompactionInputSource {
                            action_id: pending.action_id(),
                            messages: pending.projection().model_messages(),
                        }
                    }),
                    image_delivery: settings.context.effective_image_delivery(),
                    tools: self.state.resolved_tools().top_level_tools(),
                    tool_catalog_revision: self.state.tool_catalog.revision,
                };
                return self.delivery.finish_resync(receipt, action, turn, source);
            }
            command => advance_in_place(&mut self.state, command, determinism),
        };
        match result {
            Ok(transition) => {
                let turn = self
                    .state
                    .turn_view()
                    .map_err(|error| invalid_command(error.detail()))?;
                let pending_action_ids = self
                    .state
                    .pending_actions()
                    .into_iter()
                    .map(|action| action.action_id().to_string())
                    .collect();
                let settings = &self.state.config().settings;
                let source = ModelInputSource {
                    context: &self.state.context,
                    compaction: self.state.pending_compaction().map(|pending| {
                        CompactionInputSource {
                            action_id: pending.action_id(),
                            messages: pending.projection().model_messages(),
                        }
                    }),
                    image_delivery: settings.context.effective_image_delivery(),
                    tools: self.state.resolved_tools().top_level_tools(),
                    tool_catalog_revision: self.state.tool_catalog.revision,
                };
                self.delivery
                    .finish(receipt, transition, pending_action_ids, turn, source)
            }
            Err(error) => Err(core_rejection(error, command_type)),
        }
    }

    fn current_completion_action(
        &self,
        received_action_id: &str,
    ) -> Result<Action, HarnessCommandRejection> {
        self.state
            .pending_completion(received_action_id)
            .map_err(|error| core_rejection(error, "completion_model_input_resync_requested"))
    }

    pub(crate) fn inspect(&self) -> Inspection {
        let StateInspection {
            has_pending_model_input,
            status,
            active_turn_id,
            last_turn_id,
            pending_actions,
            message_count,
            token_usage,
            context_tokens,
            turn_token_usage,
        } = self.state.inspection();
        Inspection {
            has_pending_model_input,
            protocol_version: STEP_PROTOCOL_VERSION,
            status,
            active_turn_id,
            last_turn_id,
            pending_actions,
            message_count,
            context_revision: self.state.context.revision(),
            tool_catalog_revision: self.state.tool_catalog.revision,
            last_input_id: self.delivery.last_input_id(),
            token_usage,
            context_tokens,
            turn_token_usage,
            instruction_keys: crate::core::features::instructions::live_runtime_keys(&self.state),
        }
    }

    pub(crate) fn checkpoint(&self) -> Result<Checkpoint, String> {
        Checkpoint::capture(&self.state)
    }

    /// Read-only: what the active Turn admitted that the model has not seen yet. See
    /// `HarnessState::pending_model_input`.
    pub(crate) fn pending_model_input(&self) -> Vec<Message> {
        self.state.pending_model_input()
    }

    /// The model-facing names of the tools this Session runs itself: no tool
    /// call Action reaches the Runtime for their calls.
    #[cfg(feature = "python-binding")]
    pub(crate) fn core_tool_names(&self) -> Vec<&'static str> {
        crate::core::tools::execution::batch::core_tool_names(
            self.state.config().settings.tools.programmatic.is_enabled(),
        )
    }

    /// Whether the model's tool list offers `search_tool_functions` under the
    /// Session's current tools.
    #[cfg(feature = "python-binding")]
    pub(crate) fn offers_tool_discovery(&self) -> bool {
        self.state
            .resolved_tools()
            .top_level_tools()
            .iter()
            .any(|tool| crate::core::features::tool_discovery::is_direct_name(&tool.name))
    }

    /// The key of the tool each of `names` reaches as a top-level model call in
    /// this Session, in order, or `None` for a name no top-level tool has.
    #[cfg(feature = "python-binding")]
    pub(crate) fn direct_tool_keys(
        &self,
        names: &[String],
    ) -> Vec<Option<crate::core::HookToolKey>> {
        self.state.resolved_tools().direct_tool_keys(names)
    }
}

/// Renders a Core failure as a Session Protocol rejection.
///
/// Core owns state and action-correlation decisions. This interface adds the
/// wire command name and maps all other Core failures to `invalid_command`; a
/// refused configuration names its setting in `details.field`.
fn core_rejection(error: CoreError, command_type: &'static str) -> HarnessCommandRejection {
    match error {
        CoreError::QueueFull => HarnessCommandRejection::QueueFull,
        CoreError::InvalidState { state } => HarnessCommandRejection::InvalidState {
            command_type: command_type.to_string(),
            state,
        },
        CoreError::InvalidCorrelation {
            received_action_id,
            pending_action_ids,
        } => HarnessCommandRejection::InvalidCorrelation {
            received_action_id,
            pending_action_ids,
        },
        CoreError::OutputTypeMismatch => {
            coded_invalid_command(OUTPUT_TYPE_MISMATCH_CODE, error.detail())
        }
        CoreError::InvalidConfiguration { field, detail }
        | CoreError::ContextDoesNotFit { field, detail } => invalid_configuration(field, detail),
        CoreError::InvalidCommand { detail } | CoreError::Invariant { detail } => {
            invalid_command(detail)
        }
    }
}

#[cfg(test)]
mod tests;
