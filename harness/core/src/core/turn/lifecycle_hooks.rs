use crate::core::error::CoreError;
use crate::core::hooks::{
    CompletionHookOutput, HookCall, HookContextMessage, HookContextUsage, HookPoint, HookResult,
    PreAgentTurnOutput, PreLlmCallOutput, hook_action_id,
};
use crate::core::require_action_id;
use crate::core::step_protocol::Action;
use crate::core::wire::completion::CompletionCandidate;
use crate::core::wire::content::ContentBlock;
use crate::core::wire::content::validate_non_empty_content;
use crate::core::wire::message::{Message, StoredMessage};
use crate::core::wire::tool::ProtocolError;
use crate::core::wire::user_message::TurnInputKind;

#[derive(Clone, Debug, PartialEq)]
pub(crate) enum PendingLifecycleHook {
    PreAgentTurn {
        action_id: String,
        hook_binding_ids: Vec<String>,
        turn_id: String,
        /// The user's message; empty for a `Context` Turn.
        user_content: Vec<ContentBlock>,
        input_kind: TurnInputKind,
        /// A `Context` Turn's own context, which the Turn commits as its input whatever the
        /// hook answers; empty otherwise.
        context_input: Vec<ContentBlock>,
        /// The context waiting for the Turn when it started, before `context_input`.
        context_messages: Vec<HookContextMessage>,
    },
    PreLlmCall {
        action_id: String,
        hook_binding_ids: Vec<String>,
        completion_action_id: String,
    },
    PostLlmCall {
        action_id: String,
        hook_binding_ids: Vec<String>,
        completion_action_id: String,
        candidate: CompletionCandidate,
        /// What the hook reads of the context, measured when the hook is planned, before
        /// the reply joins it. The checkpoint does not keep it: a restore measures it again
        /// from the candidate's usage, the context and the configuration, which gives the
        /// same numbers under the same configuration; a Runtime keeps the Action it
        /// dispatched across a restore.
        context: HookContextUsage,
    },
    PostAgentTurn {
        action_id: String,
        hook_binding_ids: Vec<String>,
        completion_action_id: String,
        candidate: CompletionCandidate,
        /// As for `PostLlmCall`.
        context: HookContextUsage,
    },
}

impl PendingLifecycleHook {
    pub(in crate::core::turn) fn pre_agent_turn(
        turn_id: String,
        input: PreAgentTurnInput,
        hook_binding_ids: Vec<String>,
    ) -> Result<Self, CoreError> {
        if hook_binding_ids.is_empty() {
            return Err(CoreError::invariant(
                "cannot start PreAgentTurn without a matching hook binding",
            ));
        }
        let PreAgentTurnInput {
            user_content,
            input_kind,
            context_input,
            context_messages,
        } = input;
        Ok(Self::PreAgentTurn {
            action_id: hook_action_id(&turn_id, HookPoint::PreAgentTurn),
            hook_binding_ids,
            turn_id,
            user_content,
            input_kind,
            context_input,
            context_messages,
        })
    }

    pub(in crate::core::turn) fn pre_llm_call(
        completion_action_id: String,
        hook_binding_ids: Vec<String>,
    ) -> Result<Self, CoreError> {
        if hook_binding_ids.is_empty() {
            return Err(CoreError::invariant(
                "cannot start PreLlmCall without a matching hook binding",
            ));
        }
        Ok(Self::PreLlmCall {
            action_id: hook_action_id(&completion_action_id, HookPoint::PreLlmCall),
            hook_binding_ids,
            completion_action_id,
        })
    }

    pub(in crate::core::turn) fn completion_candidate(
        completion_action_id: String,
        candidate: CompletionCandidate,
        context: HookContextUsage,
        hook_binding_ids: Vec<String>,
        point: HookPoint,
    ) -> Result<Self, CoreError> {
        if hook_binding_ids.is_empty() {
            return Err(CoreError::invariant(format!(
                "cannot start {point:?} without a matching hook binding"
            )));
        }
        let action_id = hook_action_id(&completion_action_id, point);
        match point {
            HookPoint::PostLlmCall => Ok(Self::PostLlmCall {
                action_id,
                hook_binding_ids,
                completion_action_id,
                candidate,
                context,
            }),
            HookPoint::PostAgentTurn => Ok(Self::PostAgentTurn {
                action_id,
                hook_binding_ids,
                completion_action_id,
                candidate,
                context,
            }),
            _ => Err(CoreError::invalid_command(format!(
                "invalid completion hook point {point:?}"
            ))),
        }
    }

    pub(crate) fn action_id(&self) -> &str {
        match self {
            Self::PreAgentTurn { action_id, .. }
            | Self::PreLlmCall { action_id, .. }
            | Self::PostLlmCall { action_id, .. }
            | Self::PostAgentTurn { action_id, .. } => action_id,
        }
    }

    pub(crate) fn hook_binding_ids(&self) -> &[String] {
        match self {
            Self::PreAgentTurn {
                hook_binding_ids, ..
            }
            | Self::PreLlmCall {
                hook_binding_ids, ..
            }
            | Self::PostLlmCall {
                hook_binding_ids, ..
            }
            | Self::PostAgentTurn {
                hook_binding_ids, ..
            } => hook_binding_ids,
        }
    }

    fn point(&self) -> HookPoint {
        match self {
            Self::PreAgentTurn { .. } => HookPoint::PreAgentTurn,
            Self::PreLlmCall { .. } => HookPoint::PreLlmCall,
            Self::PostLlmCall { .. } => HookPoint::PostLlmCall,
            Self::PostAgentTurn { .. } => HookPoint::PostAgentTurn,
        }
    }

    pub(crate) fn action(&self, active_turn_id: &str) -> Action {
        let (effect_id, turn_id, hook_binding_ids, call) = match self {
            Self::PreAgentTurn {
                action_id,
                hook_binding_ids,
                turn_id,
                user_content,
                input_kind,
                context_input,
                context_messages,
            } => (
                action_id.clone(),
                turn_id.clone(),
                hook_binding_ids.clone(),
                HookCall::PreAgentTurn {
                    user_content: user_content.clone(),
                    input_kind: *input_kind,
                    context_messages: context_messages
                        .iter()
                        .cloned()
                        .chain((!context_input.is_empty()).then(|| HookContextMessage {
                            content: context_input.clone(),
                        }))
                        .collect(),
                },
            ),
            Self::PreLlmCall {
                action_id,
                hook_binding_ids,
                ..
            } => (
                action_id.clone(),
                active_turn_id.to_string(),
                hook_binding_ids.clone(),
                HookCall::PreLlmCall,
            ),
            Self::PostLlmCall {
                action_id,
                hook_binding_ids,
                candidate,
                context,
                ..
            } => (
                action_id.clone(),
                active_turn_id.to_string(),
                hook_binding_ids.clone(),
                HookCall::PostLlmCall {
                    candidate: candidate.clone(),
                    context: Some(context.clone()),
                },
            ),
            Self::PostAgentTurn {
                action_id,
                hook_binding_ids,
                candidate,
                context,
                ..
            } => (
                action_id.clone(),
                active_turn_id.to_string(),
                hook_binding_ids.clone(),
                HookCall::PostAgentTurn {
                    candidate: candidate.clone(),
                    context: Some(context.clone()),
                },
            ),
        };
        Action::Hook {
            effect_id,
            turn_id,
            hook_binding_ids,
            call,
        }
    }

    pub(crate) fn interrupted_completion_action_id(&self) -> Option<&str> {
        match self {
            Self::PostLlmCall {
                completion_action_id,
                ..
            }
            | Self::PostAgentTurn {
                completion_action_id,
                ..
            } => Some(completion_action_id),
            Self::PreAgentTurn { .. } | Self::PreLlmCall { .. } => None,
        }
    }
}

pub(in crate::core::turn) enum HookResolution {
    PreAgentSkip {
        turn_id: String,
        content: Vec<ContentBlock>,
        input_kind: TurnInputKind,
        reason: Vec<ContentBlock>,
    },
    PreAgentFailed {
        turn_id: String,
        content: Vec<ContentBlock>,
        input_kind: TurnInputKind,
        error: ProtocolError,
    },
    CommitPreAgentTurn {
        turn_id: String,
        /// `None` for a Turn started by context with no content.
        message: Option<StoredMessage>,
        input_kind: TurnInputKind,
    },
    ResolveCompletion(CompletionHookResolution),
}

pub(in crate::core::turn) enum CompletionHookResolution {
    PreLlm {
        completion_action_id: String,
        output: PreLlmCallOutput,
    },
    Candidate {
        stage: CompletionHookStage,
        completion_action_id: String,
        candidate: CompletionCandidate,
        /// What the hook read of the context.
        context: HookContextUsage,
        output: CompletionHookOutput,
    },
    Failed {
        completion_action_id: String,
        error: ProtocolError,
    },
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub(in crate::core::turn) enum CompletionHookStage {
    PostLlm,
    PostAgent,
}

pub(in crate::core::turn) fn resolve_lifecycle_hook(
    pending: PendingLifecycleHook,
    action_id: String,
    result: HookResult,
) -> Result<HookResolution, CoreError> {
    require_action_id(pending.action_id(), &action_id)?;
    if pending.point() != result.point() {
        return Err(CoreError::invalid_command(format!(
            "hook result {:?} does not match pending hook {:?}",
            result.point(),
            pending.point()
        )));
    }
    match (pending, result) {
        (
            PendingLifecycleHook::PreAgentTurn {
                turn_id,
                user_content,
                input_kind,
                context_input,
                ..
            },
            HookResult::PreAgentTurn(output),
        ) => match output {
            PreAgentTurnOutput::Continue {
                user_content: continued,
            } => Ok(HookResolution::CommitPreAgentTurn {
                turn_id,
                message: continued_turn_input(input_kind, context_input, continued)?,
                input_kind,
            }),
            PreAgentTurnOutput::Skip { reason } => {
                validate_non_empty_content(&reason, "pre-agent hook skip reason")?;
                Ok(HookResolution::PreAgentSkip {
                    turn_id,
                    content: reviewed_turn_input(input_kind, user_content, context_input),
                    input_kind,
                    reason,
                })
            }
        },
        (
            PendingLifecycleHook::PreLlmCall {
                completion_action_id,
                ..
            },
            HookResult::PreLlmCall(output),
        ) => Ok(HookResolution::ResolveCompletion(
            CompletionHookResolution::PreLlm {
                completion_action_id,
                output,
            },
        )),
        (
            PendingLifecycleHook::PostLlmCall {
                completion_action_id,
                candidate,
                context,
                ..
            },
            HookResult::PostLlmCall(output),
        ) => Ok(HookResolution::ResolveCompletion(
            CompletionHookResolution::Candidate {
                stage: CompletionHookStage::PostLlm,
                completion_action_id,
                candidate,
                context,
                output,
            },
        )),
        (
            PendingLifecycleHook::PostAgentTurn {
                completion_action_id,
                candidate,
                context,
                ..
            },
            HookResult::PostAgentTurn(output),
        ) => Ok(HookResolution::ResolveCompletion(
            CompletionHookResolution::Candidate {
                stage: CompletionHookStage::PostAgent,
                completion_action_id,
                candidate,
                context,
                output,
            },
        )),
        _ => unreachable!("hook point was validated above"),
    }
}

pub(in crate::core::turn) fn resolve_failed_lifecycle_hook(
    pending: PendingLifecycleHook,
    action_id: String,
    error: ProtocolError,
) -> Result<HookResolution, CoreError> {
    require_action_id(pending.action_id(), &action_id)?;
    match pending {
        PendingLifecycleHook::PreAgentTurn {
            turn_id,
            user_content,
            input_kind,
            context_input,
            ..
        } => Ok(HookResolution::PreAgentFailed {
            turn_id,
            content: reviewed_turn_input(input_kind, user_content, context_input),
            input_kind,
            error,
        }),
        PendingLifecycleHook::PreLlmCall {
            completion_action_id,
            ..
        }
        | PendingLifecycleHook::PostLlmCall {
            completion_action_id,
            ..
        }
        | PendingLifecycleHook::PostAgentTurn {
            completion_action_id,
            ..
        } => Ok(HookResolution::ResolveCompletion(
            CompletionHookResolution::Failed {
                completion_action_id,
                error,
            },
        )),
    }
}

/// What a `pre_agent_turn` hook reads and the Turn it reviews commits.
pub(in crate::core::turn) struct PreAgentTurnInput {
    pub(in crate::core::turn) user_content: Vec<ContentBlock>,
    pub(in crate::core::turn) input_kind: TurnInputKind,
    pub(in crate::core::turn) context_input: Vec<ContentBlock>,
    pub(in crate::core::turn) context_messages: Vec<HookContextMessage>,
}

/// The input a Turn commits after its pre-agent hook continues. A user's Turn commits the
/// hook's `user_content`. A `Context` Turn commits its own context, which the hook cannot
/// change, followed by any content the hook added; with neither, notifications or context
/// waiting for the Turn are its input.
fn continued_turn_input(
    input_kind: TurnInputKind,
    mut context_input: Vec<ContentBlock>,
    continued: Vec<ContentBlock>,
) -> Result<Option<StoredMessage>, CoreError> {
    match input_kind {
        TurnInputKind::User => turn_input_message(continued, input_kind),
        TurnInputKind::Context => {
            context_input.extend(continued);
            turn_input_message(context_input, input_kind)
        }
    }
}

/// The input a Turn reports when its pre-agent hook skips or fails it.
fn reviewed_turn_input(
    input_kind: TurnInputKind,
    user_content: Vec<ContentBlock>,
    context_input: Vec<ContentBlock>,
) -> Vec<ContentBlock> {
    match input_kind {
        TurnInputKind::User => user_content,
        TurnInputKind::Context => context_input,
    }
}

/// The message a Turn's input becomes: a user's message, which must not be empty, or an
/// injected context message, absent when the context is empty.
pub(in crate::core::turn) fn turn_input_message(
    content: Vec<ContentBlock>,
    input_kind: TurnInputKind,
) -> Result<Option<StoredMessage>, CoreError> {
    match input_kind {
        TurnInputKind::User => {
            validate_non_empty_content(&content, "pre-agent hook user content")?;
            Ok(Some(StoredMessage::visible(Message::user(content))))
        }
        TurnInputKind::Context if content.is_empty() => Ok(None),
        TurnInputKind::Context => {
            validate_non_empty_content(&content, "context input content")?;
            Ok(Some(StoredMessage::injected(Message::context(content))))
        }
    }
}
