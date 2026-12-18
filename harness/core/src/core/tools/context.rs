use std::collections::BTreeSet;

use crate::core::capabilities::HookBindingIndex;
use crate::core::error::CoreError;
use crate::core::features::large_output;
use crate::core::features::programmatic_tool_calling::{ProgramContext, ResolvedProgramOperation};
use crate::core::features::repeated_tool_failure::{ProgramCalls, ProgramLimit};
use crate::core::features::tool_discovery::{SearchRequest, ToolDiscoveryResult};
use crate::core::hooks::HookPoint;
use crate::core::hooks::HookToolKey;
use crate::core::tools::execution::external_call::Admission;
use crate::core::tools::external::{ExternalTool, ExternalToolCall};
use crate::core::tools::resolved::{EffectiveCall, ResolvedTools};
use crate::core::tools::result::permission_denied_result;
use crate::core::wire::tool::ToolCall;
use serde_json::Value;

use crate::core::features::permissions::{GrantKey, PermissionDecision, PermissionPolicy};

/// Everything dispatching a tool needs from the session, and nothing else.
///
/// Routing a call depends on the effective capabilities and hook points;
/// attributing the resulting action needs the turn. Model context and turn
/// phase are deliberately absent, so a tool path cannot reach the conversation
/// or the state machine — it can only describe work for the Runtime to do.
#[derive(Clone, Copy)]
pub(crate) struct ToolContext<'a> {
    tools: &'a ResolvedTools,
    hook_binding_index: &'a HookBindingIndex,
    pub(crate) turn_id: &'a str,
    /// Context length at dispatch time. Seeds replay-stable execution ids.
    pub(crate) message_count: usize,
    permission_policy: Option<&'a PermissionPolicy>,
    program_limit: Option<ProgramLimit<'a>>,
    /// The connectors whose guidance an earlier tool search of the Turn printed.
    connector_guidance_shown: &'a BTreeSet<String>,
}

impl<'a> ToolContext<'a> {
    pub(crate) fn new(
        tools: &'a ResolvedTools,
        hook_binding_index: &'a HookBindingIndex,
        turn_id: &'a str,
        message_count: usize,
        permission_policy: Option<&'a PermissionPolicy>,
        program_limit: Option<ProgramLimit<'a>>,
        connector_guidance_shown: &'a BTreeSet<String>,
    ) -> Self {
        Self {
            tools,
            hook_binding_index,
            turn_id,
            message_count,
            permission_policy,
            program_limit,
            connector_guidance_shown,
        }
    }

    pub(crate) fn resolve_direct_call(&self, call: &ToolCall) -> Result<ExternalTool, CoreError> {
        self.tools.resolve_direct_call(call)
    }

    /// Names of the tools the model is offered directly.
    pub(crate) fn model_tool_names(&self) -> impl Iterator<Item = &'a str> {
        self.tools
            .top_level_tools()
            .iter()
            .map(|tool| tool.name.as_str())
    }

    /// Runs a tool search. `printed` holds the connectors whose guidance an earlier search of the
    /// same reply printed, and gains those this search prints.
    pub(crate) fn search(
        &self,
        request: SearchRequest,
        printed: &mut BTreeSet<String>,
    ) -> ToolDiscoveryResult {
        let shown = self
            .connector_guidance_shown
            .union(printed)
            .cloned()
            .collect::<BTreeSet<_>>();
        let result = self.tools.search_with_summary(request, &shown);
        printed.extend(result.connector_guidance_shown.iter().cloned());
        result
    }

    pub(crate) fn programmatic_enabled(&self) -> bool {
        self.tools.programmatic_enabled()
    }

    pub(crate) fn large_output_policy(&self) -> &large_output::Policy {
        self.tools.large_output_policy()
    }

    pub(crate) fn hook_binding_ids(
        &self,
        point: HookPoint,
        tool_key: Option<&HookToolKey>,
    ) -> Vec<String> {
        self.hook_binding_index.select(point, tool_key)
    }

    pub(crate) fn effective_call(
        &self,
        original: &ExternalToolCall,
        arguments: Value,
    ) -> Result<EffectiveCall, CoreError> {
        self.tools.resolve_effective_call(original, arguments)
    }

    /// The one permission decision for an external call, direct or programmatic.
    pub(crate) fn admit(&self, call: &ExternalToolCall) -> Admission {
        let Some(policy) = self.permission_policy else {
            return Admission::Run;
        };
        if !call.call.is_permission_checked() {
            return Admission::Run;
        }

        match policy.evaluate(call) {
            PermissionDecision::Allow => Admission::Run,
            PermissionDecision::Deny => Admission::Deny(permission_denied_result()),
            PermissionDecision::Ask => Admission::Ask(GrantKey::derive(policy, call)),
        }
    }

    pub(crate) fn with_program_context<R>(&self, apply: impl FnOnce(ProgramContext<'_>) -> R) -> R {
        self.with_program_context_after(&[], apply)
    }

    pub(crate) fn with_program_context_after<R>(
        &self,
        earlier_siblings: &[Option<ProgramCalls>],
        apply: impl FnOnce(ProgramContext<'_>) -> R,
    ) -> R {
        let resolve_operation = |name: &str, arguments: Value| {
            let tool = self.tools.resolve_program_call(name, arguments)?;
            let pre_hook_binding_ids =
                self.hook_binding_ids(HookPoint::PreToolCall, Some(&tool.hook_tool_key()));
            Some(ResolvedProgramOperation::new(tool, pre_hook_binding_ids))
        };
        let post_hook_binding_ids = |call: &ExternalToolCall| {
            self.hook_binding_ids(HookPoint::PostToolCall, Some(&call.hook_tool_key()))
        };
        let effective_call = |original: &ExternalToolCall, arguments: Value| {
            self.effective_call(original, arguments)
        };
        let admit = |call: &ExternalToolCall| self.admit(call);
        apply(ProgramContext::new(
            self.tools.program_descriptors(),
            self.tools.agent_types(),
            self.tools.programmatic_settings(),
            self.turn_id,
            self.message_count,
            &resolve_operation,
            &post_hook_binding_ids,
            &effective_call,
            &admit,
            self.program_limit,
            earlier_siblings,
        ))
    }

    pub(crate) fn counts_repeated_failures(&self) -> bool {
        self.program_limit.is_some()
    }

    pub(crate) fn stored_program_calls(&self, call_id: &str) -> Option<ProgramCalls> {
        self.program_limit
            .and_then(|limit| limit.stored(call_id))
            .cloned()
    }
}
