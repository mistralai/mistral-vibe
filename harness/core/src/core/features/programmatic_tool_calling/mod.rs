mod code_mode;
mod context;
mod descriptor;
mod execution;
mod model;
mod prompt;
mod round_deadline;
mod settings;
mod state;
mod time_budget;
mod tools;

use crate::core::features::repeated_tool_failure::ProgramCalls;
use crate::core::wire::tool::ToolResult;
pub(crate) use context::{ProgramContext, ResolvedProgramOperation};
pub(crate) use descriptor::{ProgrammaticName, TypeScriptTool};
pub(crate) use execution::{
    AcceptedProgramResult, ProgramAdvance, ProgramInput, ProgramTransition,
    interrupted_program_content, running_program_calls,
};
pub(crate) use prompt::{Prompts, direct_tools_prompt, tool_group_inventory_prompt};
pub(crate) use round_deadline::{ApplyClock, HostStepClock};
use round_deadline::{RoundCut, RoundDeadline};
pub(crate) use settings::Settings;
pub(crate) use state::{
    PendingProgramOperation, ProgramCapture, ProgramExecution, ProgramFunctionRecord,
    ProgramOperationRecord,
};
pub(crate) use time_budget::ProgramClock;
pub(crate) use tools::{RUN_TYPESCRIPT_NAME, direct_names, direct_tools, dispatch};

pub(crate) enum ProgramOutcome {
    Pending(ProgramExecution),
    Completed(Box<CompletedProgramResult>),
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct CompletedProgramResult {
    pub(crate) result: ToolResult,
    pub(crate) calls: Option<ProgramCalls>,
}

#[cfg(test)]
pub(crate) use execution::typescript_execution_id;
