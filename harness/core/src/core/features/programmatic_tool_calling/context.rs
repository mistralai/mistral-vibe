use serde_json::Value;

use crate::core::error::CoreError;
use crate::core::features::repeated_tool_failure::{ProgramCalls, ProgramLimit};
use crate::core::tools::execution::external_call::Admission;
use crate::core::tools::external::{ExternalTool, ExternalToolCall};
use crate::core::tools::resolved::EffectiveCall;

use super::descriptor::{ProgrammaticName, TypeScriptTool};
use super::settings::Settings;

/// One program operation resolved against the same immutable session snapshot
/// as the descriptors supplied to the evaluator.
pub(crate) struct ResolvedProgramOperation {
    pub(super) tool: ExternalTool,
    pub(super) pre_hook_binding_ids: Vec<String>,
}

impl ResolvedProgramOperation {
    pub(crate) fn new(tool: ExternalTool, pre_hook_binding_ids: Vec<String>) -> Self {
        Self {
            tool,
            pre_hook_binding_ids,
        }
    }
}

/// The session projection needed to start or resume private TypeScript execution.
///
/// The session coordinator builds this value from its resolved tools and hook
/// index. The feature only sees its own settings and program
/// descriptors plus narrow callbacks for resolving operations, selecting
/// post-tool hooks, validating hook-rewritten arguments, and admitting tool
/// calls under the permission policy. Tool discovery is dispatched before
/// program execution and is never retained by replay continuations.
#[derive(Clone, Copy)]
pub(crate) struct ProgramContext<'a> {
    descriptors: &'a [TypeScriptTool],
    agent_types: &'a [String],
    settings: &'a Settings,
    turn_id: &'a str,
    message_count: usize,
    resolve_operation: &'a dyn Fn(&str, Value) -> Option<ResolvedProgramOperation>,
    post_hook_binding_ids: &'a dyn Fn(&ExternalToolCall) -> Vec<String>,
    effective_call: &'a dyn Fn(&ExternalToolCall, Value) -> Result<EffectiveCall, CoreError>,
    admit: &'a dyn Fn(&ExternalToolCall) -> Admission,
    program_limit: Option<ProgramLimit<'a>>,
    earlier_siblings: &'a [Option<ProgramCalls>],
}

impl<'a> ProgramContext<'a> {
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn new(
        descriptors: &'a [TypeScriptTool],
        agent_types: &'a [String],
        settings: &'a Settings,
        turn_id: &'a str,
        message_count: usize,
        resolve_operation: &'a dyn Fn(&str, Value) -> Option<ResolvedProgramOperation>,
        post_hook_binding_ids: &'a dyn Fn(&ExternalToolCall) -> Vec<String>,
        effective_call: &'a dyn Fn(&ExternalToolCall, Value) -> Result<EffectiveCall, CoreError>,
        admit: &'a dyn Fn(&ExternalToolCall) -> Admission,
        program_limit: Option<ProgramLimit<'a>>,
        earlier_siblings: &'a [Option<ProgramCalls>],
    ) -> Self {
        Self {
            descriptors,
            agent_types,
            settings,
            turn_id,
            message_count,
            resolve_operation,
            post_hook_binding_ids,
            effective_call,
            admit,
            program_limit,
            earlier_siblings,
        }
    }

    pub(crate) fn counts_repeated_failures(self) -> bool {
        self.program_limit.is_some()
    }

    pub(crate) fn repeated_failure_limit_reached(self, calls: Option<&ProgramCalls>) -> bool {
        self.program_limit
            .is_some_and(|limit| limit.reached(calls, self.earlier_siblings))
    }

    pub(crate) fn descriptors(self) -> &'a [TypeScriptTool] {
        self.descriptors
    }

    pub(crate) fn agent_types(self) -> &'a [String] {
        self.agent_types
    }

    pub(crate) fn settings(self) -> &'a Settings {
        self.settings
    }

    pub(crate) fn turn_id(self) -> &'a str {
        self.turn_id
    }

    pub(crate) fn message_count(self) -> usize {
        self.message_count
    }

    pub(crate) fn resolve_operation(
        self,
        name: &str,
        arguments: Value,
    ) -> Option<ResolvedProgramOperation> {
        (self.resolve_operation)(name, arguments)
    }

    pub(crate) fn post_hook_binding_ids(self, call: &ExternalToolCall) -> Vec<String> {
        (self.post_hook_binding_ids)(call)
    }

    pub(crate) fn effective_call(
        self,
        original: &ExternalToolCall,
        arguments: Value,
    ) -> Result<EffectiveCall, CoreError> {
        (self.effective_call)(original, arguments)
    }

    pub(crate) fn admit(self, call: &ExternalToolCall) -> Admission {
        (self.admit)(call)
    }

    pub(crate) fn resolve_programmatic_name(
        self,
        call: &ExternalToolCall,
    ) -> Result<ProgrammaticName, CoreError> {
        let runtime_name = call.call.programmatic_runtime_name().ok_or_else(|| {
            CoreError::invariant("programmatic approval call has no Runtime name")
        })?;
        self.descriptors
            .iter()
            .find(|descriptor| descriptor.name == runtime_name)
            .map(|descriptor| descriptor.programmatic_name.clone())
            .ok_or_else(|| {
                CoreError::invariant(format!(
                    "programmatic approval call targets unknown Runtime name {runtime_name:?}"
                ))
            })
    }
}
