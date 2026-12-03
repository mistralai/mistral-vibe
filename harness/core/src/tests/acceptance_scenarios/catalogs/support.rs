//! Builders and matchers the catalog scenarios share.

use super::*;

pub(super) fn skills_catalog(names: &[&str]) -> String {
    let entries = names
        .iter()
        .map(|name| {
            format!(
                "  <skill>\n    <name>{name}</name>\n    <description>Skill {name}.</description>\n  </skill>"
            )
        })
        .collect::<Vec<_>>();
    format!(
        "<available-skills>\n{}\n</available-skills>",
        entries.join("\n")
    )
}

pub(super) fn skills(names: &[&str]) -> Vec<SkillDefinition> {
    names
        .iter()
        .map(|name| SkillDefinition {
            name: name.to_string(),
            description: format!("Skill {name}."),
            path: format!("/skills/{name}/SKILL.md"),
        })
        .collect()
}

pub(super) fn catalog_config(placement: CatalogPlacement, skill_names: &[&str]) -> HarnessConfig {
    let mut config = config();
    config.settings.context.catalogs = placement;
    config.capabilities.skills = skills(skill_names);
    config
}

/// The connector inventory of the test configuration, which names `skill`
/// while the Session has skills.
pub(super) fn connectors_text(with_skill_tool: bool) -> String {
    let mut text = "### Searchable connector groups\n\n- file_system\n- self".to_string();
    if with_skill_tool {
        text.push_str("\n\nHere are tools that are NOT available in `run_typescript` and `search_tool_functions`, call them directly: `skill`");
    }
    text
}

/// The end of a system prompt that holds the catalogs: the skills catalog,
/// then the connector inventory.
pub(super) fn system_prompt_tail(skill_names: &[&str]) -> String {
    format!(
        "{}\n\n{}",
        skills_catalog(skill_names),
        connectors_text(true)
    )
}

pub(super) fn connectors_message(with_skill_tool: bool) -> Value {
    note("core.connectors", &connectors_text(with_skill_tool))
}

pub(super) fn connectors_overwrite(with_skill_tool: bool) -> Value {
    overwrite_note("core.connectors", &connectors_text(with_skill_tool))
}

pub(super) fn skills_message(names: &[&str]) -> Value {
    note("core.skills", &skills_catalog(names))
}

pub(super) fn skills_overwrite(names: &[&str]) -> Value {
    overwrite_note("core.skills", &skills_catalog(names))
}

pub(super) fn system_text(messages: &[Value]) -> &str {
    messages[0]["content"][0]["text"]
        .as_str()
        .expect("the first message is the system prompt")
}

/// Replaces the skills after the Turn `turn_id` answered `answer`; the
/// reconfiguration keeps that Turn's state.
pub(super) fn replace_skills(
    runtime: &mut SynchronousRuntime,
    names: &[&str],
    turn_id: &str,
    answer: &str,
) {
    let capabilities = json!({"skills": skills(names)});
    runtime.apply(
        json!({"type": "reconfigure", "changes": [{"type": "capabilities", "value": capabilities}]}),
        completed(turn_id, vec![json!({"type": "text", "text": answer})]),
    );
}

/// Catalogs as instructions, with one skill whose catalog takes about
/// `tokens` estimated tokens.
pub(super) fn large_catalog_config(tokens: usize) -> HarnessConfig {
    let mut config = catalog_config(CatalogPlacement::Instructions, &[]);
    config.capabilities.skills = vec![SkillDefinition {
        name: "large".to_string(),
        description: text_of_tokens(tokens),
        path: "/skills/large/SKILL.md".to_string(),
    }];
    config
}
