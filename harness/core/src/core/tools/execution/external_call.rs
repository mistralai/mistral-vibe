use crate::core::action_id;
use crate::core::error::CoreError;
use crate::core::features::permissions::{GrantKey, PublicArguments};
use crate::core::features::programmatic_tool_calling::ProgrammaticName;
use crate::core::hooks::{
    HookCall, HookPoint, hook_action_id, invalid_pre_tool_call_arguments, post_tool_call_warning,
};
use crate::core::step_protocol::{Action, Observation};
use crate::core::tools::execution::LargeOutputSource;
use crate::core::tools::external::ExternalToolCall;
use crate::core::tools::result::hook_keeps_error_in_front;
use crate::core::wire::message::UnknownFields;
use crate::core::wire::tool::{ToolResult, ToolResultUnknown};

/// An external tool call that Core has not committed yet: a direct call from
/// the model, or one call of a `run_typescript` program.
///
/// Each saved object keeps the fields a newer build wrote on it (ADR 0044 rule 7): the call
/// keeps its own across its stages, and each stage holds its own, so a new stage starts
/// with none.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct PendingExternalCall {
    pub(crate) call: ExternalToolCall,
    /// Fields a newer build wrote on the call object.
    pub(crate) call_unknown: UnknownFields,
    pub(crate) stage: ExternalCallStage,
}

/// The hook stages always hold at least one binding ID: Core enters them only
/// for matching bindings, and checkpoint restore rejects an empty list.
///
/// Each stage's `unknown` holds the fields a newer build wrote on the stage's object.
#[allow(clippy::large_enum_variant)]
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum ExternalCallStage {
    AwaitingPreHook {
        hook_action_id: String,
        hook_binding_ids: Vec<String>,
        unknown: UnknownFields,
    },
    AwaitingApproval {
        approval_action_id: String,
        grant_key: GrantKey,
        name: ApprovalName,
        unknown: UnknownFields,
    },
    Pending {
        /// Host time of the step that dispatched the tool Action. Checkpoints
        /// that did not record it restore without it.
        dispatched_at_unix_ms: Option<u64>,
        unknown: UnknownFields,
    },
    AwaitingPostHook {
        hook_action_id: String,
        hook_binding_ids: Vec<String>,
        result: ToolResult,
        /// How long the tool ran. None when the call was restored without the
        /// time it was sent.
        duration_ms: Option<u64>,
        unknown: UnknownFields,
        /// Fields a newer build wrote on the result object.
        result_unknown: ToolResultUnknown,
    },
}

/// The name an approval shows to the user.
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum ApprovalName {
    /// The model-visible name of the direct call.
    Direct,
    Programmatic {
        name: ProgrammaticName,
        /// Fields a newer build wrote on the name object.
        unknown: UnknownFields,
    },
}

impl ApprovalName {
    pub(crate) fn programmatic(name: ProgrammaticName) -> Self {
        Self::Programmatic {
            name,
            unknown: UnknownFields::new(),
        }
    }
}

impl ExternalCallStage {
    /// The fields a newer build wrote on this stage's object.
    pub(crate) fn unknown(&self) -> &UnknownFields {
        match self {
            Self::AwaitingPreHook { unknown, .. }
            | Self::AwaitingApproval { unknown, .. }
            | Self::Pending { unknown, .. }
            | Self::AwaitingPostHook { unknown, .. } => unknown,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum HookSide {
    Pre,
    Post,
}

/// The permission decision for one external call.
#[allow(clippy::large_enum_variant)]
pub(crate) enum Admission {
    Run,
    Deny(ToolResult),
    Ask(GrantKey),
}

impl PendingExternalCall {
    pub(crate) fn awaiting_pre_hook(call: ExternalToolCall, hook_binding_ids: Vec<String>) -> Self {
        Self {
            stage: ExternalCallStage::AwaitingPreHook {
                hook_action_id: hook_action_id(&call.action_id, HookPoint::PreToolCall),
                hook_binding_ids,
                unknown: UnknownFields::new(),
            },
            call,
            call_unknown: UnknownFields::new(),
        }
    }

    pub(crate) fn pending(call: ExternalToolCall, dispatched_at_unix_ms: Option<u64>) -> Self {
        Self {
            call,
            call_unknown: UnknownFields::new(),
            stage: ExternalCallStage::Pending {
                dispatched_at_unix_ms,
                unknown: UnknownFields::new(),
            },
        }
    }

    pub(crate) fn awaiting_approval(
        call: ExternalToolCall,
        grant_key: GrantKey,
        name: ApprovalName,
    ) -> Self {
        Self {
            stage: ExternalCallStage::AwaitingApproval {
                approval_action_id: action_id::approval(&call.action_id),
                grant_key,
                name,
                unknown: UnknownFields::new(),
            },
            call,
            call_unknown: UnknownFields::new(),
        }
    }

    /// The call as the source of its large-output write: the same call object, which keeps its
    /// own fields (ADR 0044 rule 7).
    pub(crate) fn large_output_source(&self, duration_ms: Option<u64>) -> LargeOutputSource {
        self.large_output_source_for(self.call.clone(), duration_ms)
    }

    /// `call` as the source of this call's large-output write, keeping the call object's own
    /// fields (ADR 0044 rule 7). Used when a pre-tool hook rewrote the arguments of the same call.
    pub(crate) fn large_output_source_for(
        &self,
        call: ExternalToolCall,
        duration_ms: Option<u64>,
    ) -> LargeOutputSource {
        LargeOutputSource::Direct {
            call,
            call_unknown: self.call_unknown.clone(),
            duration_ms,
            unknown: UnknownFields::new(),
        }
    }

    /// The Action that the current stage waits for.
    pub(crate) fn action(&self, turn_id: &str) -> Action {
        match &self.stage {
            ExternalCallStage::AwaitingPreHook {
                hook_action_id,
                hook_binding_ids,
                ..
            } => Action::Hook {
                effect_id: hook_action_id.clone(),
                turn_id: turn_id.to_string(),
                hook_binding_ids: hook_binding_ids.clone(),
                call: HookCall::PreToolCall {
                    tool_call: (&self.call).into(),
                },
            },
            ExternalCallStage::AwaitingApproval {
                approval_action_id,
                grant_key,
                name,
                ..
            } => {
                let display_name = match name {
                    ApprovalName::Direct => self
                        .call
                        .call
                        .direct_model_name()
                        .expect("direct approval call has a model-visible name"),
                    ApprovalName::Programmatic { name, .. } => name.display_name(),
                };
                Action::Approval {
                    effect_id: approval_action_id.clone(),
                    turn_id: turn_id.to_string(),
                    call_id: self.call.call_id.clone(),
                    grant_key: grant_key.as_str().to_string(),
                    tool_id: self.call.hook_tool_key().qualified_name,
                    display_name,
                    input: PublicArguments::from_call(&self.call).to_value(),
                }
            }
            ExternalCallStage::Pending { .. } => Action::external_tool(&self.call, turn_id),
            ExternalCallStage::AwaitingPostHook {
                hook_action_id,
                hook_binding_ids,
                result,
                duration_ms,
                ..
            } => Action::Hook {
                effect_id: hook_action_id.clone(),
                turn_id: turn_id.to_string(),
                hook_binding_ids: hook_binding_ids.clone(),
                call: HookCall::PostToolCall {
                    tool_call: (&self.call).into(),
                    tool_result: result.clone(),
                    // The hook input always carries a duration: an unknown one is 0.
                    duration_ms: duration_ms.unwrap_or(0),
                },
            },
        }
    }

    /// The ID of the Action that the current stage waits for.
    pub(crate) fn action_id(&self) -> &str {
        match &self.stage {
            ExternalCallStage::AwaitingPreHook { hook_action_id, .. }
            | ExternalCallStage::AwaitingPostHook { hook_action_id, .. } => hook_action_id,
            ExternalCallStage::AwaitingApproval {
                approval_action_id, ..
            } => approval_action_id,
            ExternalCallStage::Pending { .. } => &self.call.action_id,
        }
    }

    pub(crate) fn awaited_hook(&self, action_id: &str) -> Option<HookSide> {
        match self.stage {
            _ if self.action_id() != action_id => None,
            ExternalCallStage::AwaitingPreHook { .. } => Some(HookSide::Pre),
            ExternalCallStage::AwaitingPostHook { .. } => Some(HookSide::Post),
            _ => None,
        }
    }

    /// The failed result and the warning for arguments from the awaited
    /// pre-tool-call hooks that do not satisfy the tool's input schema.
    pub(crate) fn invalid_pre_hook_arguments(
        &self,
        detail: &str,
        turn_id: &str,
    ) -> Result<(ToolResult, Observation), CoreError> {
        let ExternalCallStage::AwaitingPreHook {
            hook_binding_ids, ..
        } = &self.stage
        else {
            return Err(CoreError::invariant(
                "hook arguments arrived for a call that awaits no pre-tool hook",
            ));
        };
        Ok(invalid_pre_tool_call_arguments(
            turn_id,
            &self.call,
            hook_binding_ids,
            detail,
        ))
    }

    /// The warning for the result that the awaited post-tool-call hook
    /// returned, if that hook left the result's two views disagreeing.
    pub(crate) fn post_hook_warning(
        &self,
        hooked: &ToolResult,
        turn_id: &str,
    ) -> Option<Observation> {
        let ExternalCallStage::AwaitingPostHook {
            hook_binding_ids,
            result,
            ..
        } = &self.stage
        else {
            return None;
        };
        post_tool_call_warning(turn_id, &self.call, hook_binding_ids, result, hooked)
    }

    /// The run time the Runtime reported, or else the time from sending the
    /// call to `now_unix_ms`.
    pub(crate) fn result_duration_ms(
        &self,
        reported_ms: Option<u64>,
        now_unix_ms: u64,
    ) -> Option<u64> {
        reported_ms.or_else(|| self.run_duration_ms(now_unix_ms))
    }

    /// How long the tool ran once its result arrives at `now_unix_ms`. None
    /// when the tool has not run, or when its pending call has no dispatch time.
    pub(crate) fn run_duration_ms(&self, now_unix_ms: u64) -> Option<u64> {
        match self.stage {
            ExternalCallStage::Pending {
                dispatched_at_unix_ms: Some(dispatched_at_unix_ms),
                ..
            } => Some(now_unix_ms.saturating_sub(dispatched_at_unix_ms)),
            ExternalCallStage::AwaitingPostHook { duration_ms, .. } => duration_ms,
            _ => None,
        }
    }

    /// Whether the model reads the error of `hooked`, the result the awaited
    /// post-tool-call hook returned, in front of its blocks: see
    /// [`hook_keeps_error_in_front`].
    pub(crate) fn post_hook_keeps_error_in_front(&self, hooked: &ToolResult) -> bool {
        let ExternalCallStage::AwaitingPostHook { result, .. } = &self.stage else {
            return false;
        };
        hook_keeps_error_in_front(result, hooked)
    }

    pub(crate) fn awaits_tool(&self, action_id: &str) -> bool {
        matches!(self.stage, ExternalCallStage::Pending { .. }) && self.action_id() == action_id
    }

    pub(crate) fn awaits_approval(&self, action_id: &str) -> bool {
        matches!(self.stage, ExternalCallStage::AwaitingApproval { .. })
            && self.action_id() == action_id
    }

    pub(crate) fn send(
        &mut self,
        call: ExternalToolCall,
        now_unix_ms: u64,
        turn_id: &str,
    ) -> Action {
        *self = Self {
            call_unknown: std::mem::take(&mut self.call_unknown),
            ..Self::pending(call, Some(now_unix_ms))
        };
        self.action(turn_id)
    }

    pub(crate) fn await_approval(
        &mut self,
        call: ExternalToolCall,
        grant_key: GrantKey,
        name: ApprovalName,
        turn_id: &str,
    ) -> Action {
        *self = Self {
            call_unknown: std::mem::take(&mut self.call_unknown),
            ..Self::awaiting_approval(call, grant_key, name)
        };
        self.action(turn_id)
    }

    pub(crate) fn await_post_hook(
        &mut self,
        hook_binding_ids: Vec<String>,
        result: ToolResult,
        duration_ms: Option<u64>,
        turn_id: &str,
    ) -> Action {
        self.stage = ExternalCallStage::AwaitingPostHook {
            hook_action_id: hook_action_id(&self.call.action_id, HookPoint::PostToolCall),
            hook_binding_ids,
            result,
            duration_ms,
            unknown: UnknownFields::new(),
            result_unknown: ToolResultUnknown::default(),
        };
        self.action(turn_id)
    }
}
