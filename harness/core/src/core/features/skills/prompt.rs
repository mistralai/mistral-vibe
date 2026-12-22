use serde::{Deserialize, Serialize};

use crate::core::config::HarnessConfig;
use crate::core::error::CoreError;
use crate::core::helpers::{single_line, without_line_breaks};
use crate::core::tools::resolved::{offers_discovery, skill_listing_tool_groups};

use super::SkillDefinition;

const RULES_INTRO: &str = r#"## Available Skills

Skills contain task-specific instructions. When a request matches a skill description, proactively call the `skill` tool with its exact name before starting the task, then follow the loaded instructions. If that skill's full instructions are already present in the current context, follow them without calling `skill` again. Load every skill that materially applies."#;

const CATALOG_NAME_RULE: &str = "Call `skill` only with a name listed under `## Skill catalog`. Connector names and unlisted names in skill instructions are not skills.";

const LOADING_RULE: &str = "Load a skill only with `skill`, never by reading its root `SKILL.md` path with `read_file`. A listed skill's files may not exist until `skill` loads it. After loading, use `read_file` only for support or reference files mentioned by the loaded skill.";

/// Text for the skills that `search_tool_functions` lists with their connector. Core's defaults
/// live in `default_prompts.json`.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Prompts {
    /// Says where connector skills are, while `## Skill catalog` lists other skills.
    pub connector_skills: String,
    /// `connector_skills` for a Session whose catalog lists no skill.
    pub connector_skills_without_catalog: String,
    /// The names `skill` accepts, while connector skills exist.
    pub connector_skill_names: String,
    /// `connector_skill_names` for a Session whose catalog lists no skill.
    pub connector_skill_names_without_catalog: String,
    /// The names `skill` also accepts, in the `core.skills` note when catalogs are instructions:
    /// it adds to the system prompt's catalog-name rule.
    pub connector_skill_names_as_instructions: String,
    /// Precedes the connector guidance of a `search_tool_functions` result that lists skills.
    pub search_note: String,
    /// Where the `skill` tool description says skills are listed, while connector skills exist
    /// and the catalogs are in the system prompt.
    pub tool_description_location: String,
    /// `tool_description_location` for a Session whose catalog lists no skill.
    pub tool_description_location_without_catalog: String,
}

impl Prompts {
    pub(crate) fn validate(&self) -> Result<(), CoreError> {
        if [
            &self.connector_skills,
            &self.connector_skills_without_catalog,
            &self.connector_skill_names,
            &self.connector_skill_names_without_catalog,
            &self.connector_skill_names_as_instructions,
            &self.search_note,
            &self.tool_description_location,
            &self.tool_description_location_without_catalog,
        ]
        .iter()
        .any(|value| value.trim().is_empty())
        {
            return Err(CoreError::invalid_configuration(
                "settings.prompts.skills",
                "skill prompts must not be empty",
            ));
        }
        Ok(())
    }
}

/// Where the model finds the Session's skills.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct SkillListing {
    /// `## Skill catalog` lists a skill.
    pub(crate) cataloged: bool,
    /// `search_tool_functions` lists a skill with its connector.
    pub(crate) connector_skills: bool,
    /// The system prompt and the `skill` description name connector skills. With catalogs in
    /// the system prompt, while `search_tool_functions` lists one. With catalogs as
    /// instructions, while a tool group has skills, listed or not, in a Session that offers
    /// `search_tool_functions`: a sign-in that lists them then changes only the `core.skills`
    /// note, and the system prompt and tools keep their prompt cache.
    pub(crate) names_connector_skills: bool,
}

/// Whether the Session offers `skill`, its rules and the guidance that names it: while
/// `## Skill catalog` lists a skill or the system prompt names connector skills (see
/// [`SkillListing::names_connector_skills`]). Otherwise the Session gets the same request as
/// one with no skill.
pub(crate) fn exposed(config: &HarnessConfig) -> bool {
    if config.settings.tools.skills.is_disabled() {
        return false;
    }
    let listing = SkillListing::of(config);
    listing.cataloged || listing.names_connector_skills
}

impl SkillListing {
    pub(crate) fn of(config: &HarnessConfig) -> Self {
        let connector_skills = !skill_listing_tool_groups(config).is_empty();
        let names_connector_skills = if config.settings.context.catalogs.is_system_prompt() {
            connector_skills
        } else {
            config.tool_groups().any(|group| !group.skills.is_empty()) && offers_discovery(config)
        };
        Self {
            cataloged: config.skills().next().is_some(),
            connector_skills,
            names_connector_skills,
        }
    }
}

/// The skill rules of the system prompt. With catalogs as instructions, the connector paragraph
/// is in the `core.skills` note, so the system prompt changes with the catalog's content only
/// as it does without connector skills: the name rule names `<skills>` blocks only when the
/// catalog lists no skill.
pub(crate) fn rules_prompt_section(config: &HarnessConfig) -> String {
    let listing = SkillListing::of(config);
    let prompts = &config.settings.prompts.skills;
    let rules: Vec<&str> = match (
        listing.names_connector_skills,
        config.settings.context.catalogs.is_system_prompt(),
        listing.cataloged,
    ) {
        (true, true, _) => connector_rules(prompts, listing).to_vec(),
        (true, false, false) => vec![&prompts.connector_skill_names_without_catalog],
        _ => vec![CATALOG_NAME_RULE],
    };
    std::iter::once(RULES_INTRO)
        .chain(rules)
        .chain([LOADING_RULE])
        .collect::<Vec<_>>()
        .join("\n\n")
}

fn connector_rules(prompts: &Prompts, listing: SkillListing) -> [&str; 2] {
    if listing.cataloged {
        [&prompts.connector_skills, &prompts.connector_skill_names]
    } else {
        [
            &prompts.connector_skills_without_catalog,
            &prompts.connector_skill_names_without_catalog,
        ]
    }
}

pub(crate) fn catalog_prompt_section<'a>(
    skills: impl IntoIterator<Item = &'a SkillDefinition>,
) -> Option<String> {
    let entries = skills
        .into_iter()
        .map(|skill| {
            format!(
                "- {}: {}",
                without_line_breaks(&skill.name),
                single_line(&skill.description)
            )
        })
        .collect::<Vec<_>>();
    if entries.is_empty() {
        return None;
    }
    Some(format!("## Skill catalog\n\n{}", entries.join("\n")))
}

/// The `core.skills` note when catalogs are instructions: the catalog, then where connector
/// skills are while `search_tool_functions` lists some. With a catalog skill, its name rule adds
/// to the system prompt's catalog-name rule; without one, the system prompt's rule already names
/// `<skills>` blocks.
pub(crate) fn catalog_note(config: &HarnessConfig) -> Option<String> {
    let listing = SkillListing::of(config);
    let prompts = &config.settings.prompts.skills;
    let mut sections = catalog_prompt_section(config.skills())
        .into_iter()
        .collect::<Vec<_>>();
    if listing.connector_skills {
        let [connector_skills, _] = connector_rules(prompts, listing);
        sections.push(connector_skills.to_string());
        if listing.cataloged {
            sections.push(prompts.connector_skill_names_as_instructions.clone());
        }
    }
    (!sections.is_empty()).then(|| sections.join("\n\n"))
}
