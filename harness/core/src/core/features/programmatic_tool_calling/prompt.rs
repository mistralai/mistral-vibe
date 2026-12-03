use crate::core::error::CoreError;
use crate::core::helpers::{render_template, validate_template};
use serde::{Deserialize, Serialize};
use std::collections::HashSet;

/// Program tool text. Core's defaults live in `default_prompts.json`.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Prompts {
    pub description: String,
    /// `description` for a Session that offers no `search_tool_functions`.
    pub description_without_discovery: String,
    /// Stable usage guidance rendered before product instructions.
    pub tool_use: String,
    /// `tool_use` for a Session that offers no `search_tool_functions`.
    pub tool_use_without_discovery: String,
    /// Connector inventory, which ends the system prompt after product instructions and
    /// the other catalogs; requires `{groups}`.
    pub tool_groups: String,
    /// Names the direct-only tools after the connector inventory; requires `{tools}`.
    pub direct_tools: String,
    pub current_time: String,
}

impl Prompts {
    pub(crate) fn validate(&self) -> Result<(), CoreError> {
        if [
            &self.description,
            &self.description_without_discovery,
            &self.tool_use,
            &self.tool_use_without_discovery,
            &self.current_time,
        ]
        .iter()
        .any(|value| value.trim().is_empty())
        {
            return Err(CoreError::invalid_configuration(
                "settings.prompts.programs",
                "program prompts must not be empty",
            ));
        }
        validate_template(
            &self.tool_groups,
            &["groups"],
            "settings.prompts.programs.tool_groups",
        )?;
        validate_template(
            &self.direct_tools,
            &["tools"],
            "settings.prompts.programs.direct_tools",
        )
    }
}

pub(crate) fn tool_group_inventory_prompt<'a>(
    groups: impl IntoIterator<Item = &'a str>,
    template: &str,
) -> String {
    let mut seen = HashSet::new();
    let groups = groups
        .into_iter()
        .filter(|name| seen.insert(*name))
        .map(|name| format!("- {name}"))
        .collect::<Vec<_>>()
        .join("\n");
    render_template(template, &[("groups", &groups)]).expect("validated tool groups prompt")
}

pub(crate) fn direct_tools_prompt<'a>(
    names: impl IntoIterator<Item = &'a str>,
    template: &str,
) -> Option<String> {
    let tools = names
        .into_iter()
        .map(|name| format!("`{name}`"))
        .collect::<Vec<_>>();
    if tools.is_empty() {
        return None;
    }
    Some(
        render_template(template, &[("tools", &tools.join(", "))])
            .expect("validated direct tools prompt"),
    )
}
