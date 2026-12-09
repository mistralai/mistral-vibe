//! Model-facing agent operations.

mod agent_types;
mod prompts;
mod settings;
mod tools;

pub(crate) use agent_types::{AgentTypeDefinition, validate_agent_types};
pub(crate) use prompts::{Prompts, catalog_prompt_section};
pub(crate) use settings::{Mode, validate_reconfiguration};
pub(crate) use tools::{ToolName, check_spawn_domain, explain_spawn_schema_error, tools};

pub(crate) const NAMESPACE: &str = "agents";
