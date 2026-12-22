#![expect(
    dead_code,
    reason = "private contract types are reflected by Schemars rather than constructed"
)]

use schemars::JsonSchema;
use serde_json::Value;

use crate::core::config::HarnessConfig;
use crate::core::tools::external::RuntimeBuiltinToolName;
use crate::core::tools::schema::ToolSchema;

use super::SkillListing;

/// The `skill` tool description, naming where skills are listed: `location` follows
/// "listed in".
fn description(location: &str) -> String {
    format!(
        "Load a specialized skill that provides domain-specific instructions and workflows. \
         When a task matches one of the available skills listed in {location}, call this tool \
         with the exact skill name to load the full skill instructions. Only listed names are \
         valid. Call exactly with {{\"name\":\"<exact name>\"}}; no other argument keys are \
         accepted."
    )
}

/// Where skills are listed with catalogs in the system prompt.
const SYSTEM_PROMPT_LOCATION: &str = "your system prompt";

/// [`SYSTEM_PROMPT_LOCATION`] for a Session whose catalogs are instructions.
const INSTRUCTIONS_CATALOG_LOCATION: &str = "`## Skill catalog`";

#[derive(JsonSchema)]
#[schemars(deny_unknown_fields)]
struct SkillReadArguments {
    #[schemars(length(min = 1))]
    /// The exact name of the skill to load from the available skills.
    name: String,
}

#[derive(JsonSchema)]
#[schemars(transparent)]
struct SkillReadResult(String);

#[derive(Clone, Copy, Debug, Eq, Hash, PartialEq)]
pub(crate) enum ToolName {
    Read,
}

impl ToolName {
    pub(crate) fn direct_name(self) -> &'static str {
        match self {
            Self::Read => "skill",
        }
    }

    pub(crate) fn runtime_tool(self) -> RuntimeBuiltinToolName {
        match self {
            Self::Read => RuntimeBuiltinToolName::SkillRead,
        }
    }

    pub(crate) fn function_name(self) -> &'static str {
        match self {
            Self::Read => "read",
        }
    }
}

pub(crate) struct ToolSpec {
    pub(crate) name: ToolName,
    pub(crate) description: String,
    pub(crate) input_schema: Value,
    pub(crate) output_schema: Value,
}

pub(crate) struct DirectToolSpec {
    pub(crate) name: ToolName,
    pub(crate) description: String,
    pub(crate) input_schema: Value,
}

pub(crate) fn tool() -> ToolSpec {
    ToolSpec {
        name: ToolName::Read,
        description: description(SYSTEM_PROMPT_LOCATION),
        input_schema: SkillReadArguments::tool_schema(),
        output_schema: SkillReadResult::tool_schema(),
    }
}

/// The model-facing `skill` tool, whose description says where the skills are listed. With
/// catalogs as instructions and a catalog skill, it names the catalog alone, as the system
/// prompt's name rule does: the `core.skills` note names connector skills.
pub(crate) fn direct_tool(config: &HarnessConfig) -> Option<DirectToolSpec> {
    if !super::exposed(config) {
        return None;
    }
    let listing = SkillListing::of(config);
    let prompts = &config.settings.prompts.skills;
    let location = match (
        listing.names_connector_skills,
        listing.cataloged,
        config.settings.context.catalogs.is_system_prompt(),
    ) {
        (true, false, _) => prompts.tool_description_location_without_catalog.as_str(),
        (true, true, true) => prompts.tool_description_location.as_str(),
        (_, _, true) => SYSTEM_PROMPT_LOCATION,
        (_, _, false) => INSTRUCTIONS_CATALOG_LOCATION,
    };
    Some(DirectToolSpec {
        name: ToolName::Read,
        description: description(location),
        input_schema: SkillReadArguments::tool_schema(),
    })
}

pub(crate) fn is_direct_name(name: &str) -> bool {
    name == ToolName::Read.direct_name()
}
