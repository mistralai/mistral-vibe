use crate::core::config::{HarnessConfig, HarnessConfigUpdate};
use crate::core::features::background_processes;
use crate::core::features::catalogs::{self, CatalogPlacement};
use crate::core::features::model_wait;
use crate::core::features::skills;
use crate::core::features::subagents;
#[cfg(test)]
use crate::core::prompt::PromptSettings;
use crate::core::tools::resolved::offers_discovery;

pub(crate) fn configuration_update_changes_system_prompt(
    current: &HarnessConfig,
    update: &HarnessConfigUpdate,
) -> bool {
    update.system_instructions.is_some()
        || update.capabilities.is_some()
        || update.plugins.is_some()
        || update.settings.as_ref().is_some_and(|settings| {
            current.settings.context.catalogs != settings.context.catalogs
                || current.settings.prompts.guidance != settings.prompts.guidance
                || current.settings.prompts.programs != settings.prompts.programs
                || current.settings.prompts.agent_tools != settings.prompts.agent_tools
                || current.settings.prompts.skills != settings.prompts.skills
                || current
                    .settings
                    .tools
                    .command_environment
                    .changes_system_prompt(&settings.tools.command_environment)
                || current
                    .settings
                    .tools
                    .background_processes
                    .changes_system_prompt(settings.tools.background_processes)
                || (settings.tools.background_processes.is_enabled()
                    && current.settings.tools.bash.descriptions != settings.tools.bash.descriptions)
                || current
                    .settings
                    .tools
                    .subagents
                    .changes_system_prompt(&settings.tools.subagents)
                // The background-process section names `wait` only when it is offered.
                || model_wait::is_offered(&current.settings.tools)
                    != model_wait::is_offered(&settings.tools)
        })
}

/// The system prompt the model reads: [`budgeted_system_prompt`], without the
/// catalogs when they are held as instructions.
pub(crate) fn generated_system_prompt(
    config: &HarnessConfig,
    tool_group_inventory_prompt_section: &str,
) -> String {
    match config.settings.context.catalogs {
        CatalogPlacement::SystemPrompt => {
            budgeted_system_prompt(config, tool_group_inventory_prompt_section)
        }
        CatalogPlacement::Instructions => base_sections(config).join("\n\n"),
    }
}

/// The base sections (generic prompt and use-case instructions), then the
/// catalogs, the connector inventory last. Size checks use it in every mode, so
/// a configuration fits the same budgets wherever its catalogs go.
pub(crate) fn budgeted_system_prompt(
    config: &HarnessConfig,
    tool_group_inventory_prompt_section: &str,
) -> String {
    let mut sections = base_sections(config);
    sections.extend(catalogs::render_for_system_prompt(
        config,
        tool_group_inventory_prompt_section,
    ));
    sections.join("\n\n")
}

fn base_sections(config: &HarnessConfig) -> Vec<String> {
    let mut sections = vec![build_generic_system_prompt(config)];
    let system_instructions = config.system_instructions.trim();
    if !system_instructions.is_empty() {
        sections.push(format!("## Use-case instructions\n\n{system_instructions}"));
    }
    sections.retain(|section| !section.trim().is_empty());
    sections
}

fn build_generic_system_prompt(config: &HarnessConfig) -> String {
    let prompts = &config.settings.prompts;
    let programmatic = config.settings.tools.programmatic.is_enabled();
    let discovery = offers_discovery(config);
    // Name the `skill` tool only when the Session exposes it.
    let skills_on = skills::exposed(config);
    let mut sections = prompts.guidance.sections(skills_on, discovery);
    if discovery {
        sections.push(prompts.programs.tool_use.clone());
    } else if programmatic {
        sections.push(prompts.programs.tool_use_without_discovery.clone());
    }
    if config.settings.tools.background_processes.is_enabled() {
        let command_profile = config
            .settings
            .tools
            .command_environment
            .profile()
            .expect("validated background processes have a command environment");
        sections.push(background_processes::prompt_section(
            command_profile,
            model_wait::is_offered(&config.settings.tools),
            config
                .settings
                .tools
                .background_processes
                .ends_wake_idle_agent(),
            config.settings.tools.bash.descriptions,
        ));
    }
    // An agent that cannot create children reads only the guidance for the tools it has.
    let agent_tools = &config.settings.tools.subagents;
    if agent_tools.can_spawn() && !agent_tools.at_depth_limit() {
        let prompts = &config.settings.prompts.agent_tools;
        let mut guidance = vec![prompts.guidance_intro.as_str()];
        if agent_tools.can_list_configs() {
            guidance.push(&prompts.list_configs_guidance);
        }
        guidance.push(&prompts.guidance);
        let limits = prompts.spawn_limits_guidance(agent_tools);
        if let Some(limits) = limits.as_deref() {
            guidance.push(limits);
        }
        guidance.push(if agent_tools.children_wake_idle_parent() {
            &prompts.results_wake_guidance
        } else {
            &prompts.wait_guidance
        });
        guidance.push(&prompts.closing_guidance);
        let mut section = guidance.join(" ");
        if agent_tools.can_list_configs()
            && let Some(catalog) = subagents::catalog_prompt_section(
                &prompts.config_catalog,
                &prompts.config_catalog_more,
                config.capabilities.agent_types.iter(),
            )
        {
            section.push_str("\n\n");
            section.push_str(&catalog);
        }
        sections.push(section);
    } else if agent_tools.is_enabled() {
        let prompts = &config.settings.prompts.agent_tools;
        let mut section = prompts.messaging_guidance.clone();
        if let Some(depth_limit) = prompts.messaging_depth_limit_guidance(agent_tools) {
            section.push(' ');
            section.push_str(&depth_limit);
        }
        sections.push(section);
    }
    if skills_on {
        sections.push(skills::rules_prompt_section(config));
    }
    if programmatic {
        sections.push(prompts.programs.current_time.clone());
    }
    sections.join("\n\n")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::capabilities::{
        HarnessCapabilitySet, KnowledgeFolderAccess, KnowledgeFolderDefinition,
        PluginContextDefinition,
    };
    use crate::core::prompt::settings::GuidanceSettings;
    use crate::core::testing::*;
    use crate::core::tools::resolved::ResolvedTools;

    fn prompt_with_research_skill(guidance: GuidanceSettings) -> String {
        let mut config = config();
        config.settings.prompts.guidance = guidance;
        config.capabilities.skills.push(SkillDefinition {
            name: "research".to_string(),
            description: "Research unfamiliar topics.".to_string(),
            path: "/skills/research/SKILL.md".to_string(),
        });
        let resolved_tools = ResolvedTools::compile(&config).expect("tools resolve");
        budgeted_system_prompt(
            &config,
            resolved_tools.tool_group_inventory_prompt_section(),
        )
    }

    /// *Prepare*: A Session with skills and searchable tools and the default prompts.
    /// *Do*: Build its system prompt.
    /// *Assert*: It has no intro stance and no autonomy section, but still says how to reach
    /// skills and tools, in its own paragraph at the start.
    #[test]
    fn default_guidance_renders_no_intro_or_autonomy_section() {
        let prompt = prompt_with_research_skill(PromptSettings::default().guidance);

        assert!(prompt.starts_with(
            "Find relevant skills with the `skill` tool, discover additional tools with `search_tool_functions`, and call them using `run_typescript`.\n\n## Using tool functions via run_typescript"
        ));
        assert!(!prompt.contains("You help users get complex tasks done."));
        assert!(!prompt.contains("## Autonomy and initiative"));
        assert!(!prompt.contains("approval mechanism"));
        assert!(!prompt.contains("\n\n\n"));
    }
    /// *Prepare*: One agent with every agent operation and one that can only send messages,
    /// as on the deepest allowed level.
    /// *Do*: Build both system prompts.
    /// *Assert*: The agent that can create children reads the full agents guidance; the other
    /// reads the messaging guidance, which names no child operation.
    #[test]
    fn an_agent_that_cannot_spawn_reads_only_the_messaging_guidance() {
        let prompts = PromptSettings::default().agent_tools;
        let parent = config();
        let mut leaf = config();
        leaf.settings.tools.subagents = serde_json::from_value(json!({
            "mode": "enabled",
            "operations": ["send_message"],
        }))
        .expect("send_message-only agent tools are valid");

        let parent_prompt = build_generic_system_prompt(&parent);
        let leaf_prompt = build_generic_system_prompt(&leaf);

        assert!(parent_prompt.contains(&prompts.guidance));
        assert!(!parent_prompt.contains(&prompts.messaging_guidance));
        assert!(leaf_prompt.contains(&prompts.messaging_guidance));
        assert!(!leaf_prompt.contains("list_configs"));
        assert!(!leaf_prompt.contains("spawn"));
    }
    /// *Prepare*: An agent that can create children, whose children do not wake it.
    /// *Do*: Build its system prompt.
    /// *Assert*: It reads that a child's message does not mean the child has finished, and
    /// that it calls 'wait' again when it needs that child's result.
    #[test]
    fn a_parent_reads_that_a_childs_message_is_not_its_result() {
        let prompt = build_generic_system_prompt(&config());

        assert!(prompt.contains(
            "A message from a child does not mean it has finished: if you need its result, \
             call 'wait' again."
        ));
    }

    /// *Prepare*: An agent that can create children, whose children do not wake it.
    /// *Do*: Build its system prompt.
    /// *Assert*: It reads that after a user message that arrives while children it needs still
    /// run, it answers the message and calls 'wait' again.
    #[test]
    fn a_parent_reads_that_it_waits_again_after_a_user_message() {
        let prompt = build_generic_system_prompt(&config());

        assert!(prompt.contains(
            "If a user message arrives while children you need still run, answer it, then \
             call 'wait' again."
        ));
    }

    #[test]
    fn spawning_agents_guidance_renders_configured_concurrency_and_depth_limits() {
        let prompt_for = |subagents: serde_json::Value| {
            let mut config = config();
            config.settings.tools.subagents = serde_json::from_value(subagents).unwrap();
            build_generic_system_prompt(&config)
        };

        let root_shallow = prompt_for(json!({
            "mode": "enabled",
            "concurrent_child_turn_limit": 10,
            "max_depth": 1,
            "current_depth": 0,
        }));
        let root_deep = prompt_for(json!({
            "mode": "enabled",
            "concurrent_child_turn_limit": 4,
            "max_depth": 3,
            "current_depth": 0,
        }));
        let root_two = prompt_for(json!({
            "mode": "enabled",
            "concurrent_child_turn_limit": 4,
            "max_depth": 2,
            "current_depth": 0,
        }));
        let mid_level = prompt_for(json!({
            "mode": "enabled",
            "concurrent_child_turn_limit": 4,
            "max_depth": 2,
            "current_depth": 1,
        }));
        let lowered_depth = prompt_for(json!({
            "mode": "enabled",
            "concurrent_child_turn_limit": 4,
            "max_depth": 1,
            "current_depth": 1,
        }));
        let omitted = prompt_for(json!({"mode": "enabled"}));

        assert!(root_shallow.contains("Limit on concurrent subagents in this Session Tree: 10."));
        assert!(root_shallow.contains(
            "This tree-wide budget counts active non-root turns across the tree (including your own turn and active non-root ancestors if you are a subagent)."
        ));
        assert!(root_shallow.contains(
            "A spawn, or a message that starts a turn in an idle child, past this limit is refused, not queued; stay within this tree-wide limit and start another child turn only once a slot is free."
        ));
        assert!(!root_shallow.contains("A spawn past this limit is refused, not queued;"));
        assert!(!root_shallow.contains("reserves the name"));
        assert!(root_shallow.contains(
            "Subagent depth limit below '/root': 1. Subagents you start cannot start subagents of their own."
        ));

        assert!(root_deep.contains("Limit on concurrent subagents in this Session Tree: 4."));
        assert!(root_deep.contains(
            "Subagent depth limit below '/root': 3. Subagents at depth 3 below '/root' cannot start subagents of their own."
        ));

        assert_eq!(mid_level, root_two);
        assert!(mid_level.contains("Limit on concurrent subagents in this Session Tree: 4."));
        assert!(mid_level.contains(
            "Subagent depth limit below '/root': 2. Subagents at depth 2 below '/root' cannot start subagents of their own."
        ));

        assert!(lowered_depth.contains("You cannot start child agents (subagents)."));
        assert!(lowered_depth.contains(
            "Subagent depth limit below '/root': 1. You are at the depth limit and cannot start subagents"
        ));
        assert!(!lowered_depth.contains("You can start child agents"));
        assert!(!lowered_depth.contains("A child is cheap"));
        assert!(!lowered_depth.contains("Limit on concurrent subagents"));

        assert!(!omitted.contains("Limit on concurrent subagents"));
        assert!(!omitted.contains("Subagent depth limit"));
    }
    #[test]
    fn depth_limited_messaging_agent_is_told_it_cannot_start_subagents() {
        let prompt_for = |subagents: serde_json::Value| {
            let mut config = config();
            config.settings.tools.subagents = serde_json::from_value(subagents).unwrap();
            build_generic_system_prompt(&config)
        };

        let at_depth_one = prompt_for(json!({
            "mode": "enabled",
            "operations": ["send_message"],
            "concurrent_child_turn_limit": 10,
            "max_depth": 1,
            "current_depth": 1,
        }));
        let at_depth_two = prompt_for(json!({
            "mode": "enabled",
            "operations": ["send_message"],
            "max_depth": 2,
            "current_depth": 2,
        }));
        let disabled_below_limit = prompt_for(json!({
            "mode": "enabled",
            "operations": ["send_message"],
            "max_depth": 2,
            "current_depth": 1,
        }));

        assert!(at_depth_one.contains("You cannot start child agents (subagents)."));
        assert!(at_depth_one.contains("messaging an unknown agent path does not create an agent"));
        assert!(at_depth_one.contains(
            "Subagent depth limit below '/root': 1. You are at the depth limit and cannot start subagents; do the work yourself or report back to your parent."
        ));
        assert!(!at_depth_one.contains("spawn"));

        assert!(at_depth_two.contains(
            "Subagent depth limit below '/root': 2. You are at the depth limit and cannot start subagents"
        ));

        assert!(disabled_below_limit.contains("You cannot start child agents (subagents)."));
        assert!(!disabled_below_limit.contains("at the depth limit"));
    }
    /// *Prepare*: Two agents that can create children, one with `list_configs` and one without.
    /// *Do*: Build both system prompts.
    /// *Assert*: Only the agent with `list_configs` is told to call it or reads about configs.
    #[test]
    fn agents_guidance_names_list_configs_only_when_it_is_enabled() {
        let prompts = PromptSettings::default().agent_tools;
        let with_list_configs = config();
        let mut without_list_configs = config();
        without_list_configs.settings.tools.subagents = serde_json::from_value(json!({
            "mode": "enabled",
            "operations": ["list", "spawn", "send_message", "interrupt"],
        }))
        .expect("agent tools without list_configs are valid");

        let with_prompt = build_generic_system_prompt(&with_list_configs);
        let without_prompt = build_generic_system_prompt(&without_list_configs);

        assert!(with_prompt.contains(&format!(
            "{} {} {}",
            prompts.guidance_intro, prompts.list_configs_guidance, prompts.guidance
        )));
        assert!(
            without_prompt.contains(&format!("{} {}", prompts.guidance_intro, prompts.guidance))
        );
        assert!(!without_prompt.contains("config"));
    }
    #[test]
    fn agents_guidance_lists_agent_types_only_with_list_configs() {
        let prompts = PromptSettings::default().agent_tools;
        let mut with_list_configs = config();
        with_list_configs.capabilities.agent_types = vec![
            subagents::AgentTypeDefinition {
                name: "researcher".to_string(),
                description: "Looks up prices.".to_string(),
                path: String::new(),
            },
            subagents::AgentTypeDefinition {
                name: "billing".to_string(),
                description: "Lists invoices.".to_string(),
                path: String::new(),
            },
        ];
        with_list_configs.plugins.push(PluginContextDefinition {
            name: "finance".to_string(),
            description: "Finance tools.".to_string(),
            path: "/plugins/finance".to_string(),
            capabilities: HarnessCapabilitySet {
                agent_types: vec![subagents::AgentTypeDefinition {
                    name: "finance:researcher".to_string(),
                    description: "Research reports.".to_string(),
                    path: "/plugins/finance/agents/researcher.toml".to_string(),
                }],
                ..HarnessCapabilitySet::default()
            },
        });
        let mut without_list_configs = with_list_configs.clone();
        without_list_configs.settings.tools.subagents = serde_json::from_value(json!({
            "mode": "enabled",
            "operations": ["list", "spawn", "send_message", "interrupt"],
        }))
        .expect("agent tools without list_configs are valid");

        let with_prompt = build_generic_system_prompt(&with_list_configs);
        let without_prompt = build_generic_system_prompt(&without_list_configs);

        assert!(with_prompt.contains(&format!(
            "{}\n\n{}\n- `researcher`: Looks up prices.\n- `billing`: Lists invoices.",
            prompts.closing_guidance, prompts.config_catalog
        )));
        assert!(!without_prompt.contains("`researcher`"));
        assert!(!with_prompt.contains("finance:researcher"));
        assert!(!build_generic_system_prompt(&config()).contains(&prompts.config_catalog));
    }
    #[test]
    fn system_prompt_indexes_generic_tool_groups_and_skills() {
        let mut config = config();
        config.system_instructions = "Product instructions before dynamic catalogs.".to_string();
        config.capabilities.tool_groups.push(ToolGroupDefinition {
            name: "calendar".to_string(),
            description: "Read and update calendars.".to_string(),
            metadata: None,
            icon_url: None,
            skills: Vec::new(),
            tools: vec![ProvidedToolDefinition {
                name: "list_events".to_string(),
                description: "List events.".to_string(),
                input_schema: json!({"type": "object"}),
                output_schema: None,
                exposure: ProvidedToolExposure::Programmatic,
                direct_name: None,
            }],
        });
        config.capabilities.skills.push(SkillDefinition {
            name: "review".to_string(),
            description: "Review <code> safely.".to_string(),
            path: "/skills/review<&/SKILL.md".to_string(),
        });
        config
            .capabilities
            .knowledge_folders
            .push(KnowledgeFolderDefinition {
                name: "project".to_string(),
                description: "Project context.".to_string(),
                path: "/knowledge/project/KNOWLEDGE.md".to_string(),
                access: KnowledgeFolderAccess::ReadWrite,
            });

        let step = advance(
            initial_state(config).unwrap(),
            user_message("work", UserMessageMode::Queue),
        )
        .unwrap();

        let system_prompt = message_text(&step.state.context.messages()[0]);
        assert!(system_prompt.contains("- calendar"));
        assert!(system_prompt.contains("- self"));
        assert!(!system_prompt.contains("Read and update calendars."));
        assert!(!system_prompt.contains("Coordinate bounded waits"));
        assert!(!system_prompt.contains("`tools.self.sleep({ seconds })`"));
        assert!(system_prompt.contains("- review: Review <code> safely."));
        assert!(!system_prompt.contains("/skills/review"));
        assert!(
            system_prompt.contains(
                "- project (read_write, /knowledge/project/KNOWLEDGE.md): Project context."
            )
        );
        assert!(system_prompt.contains("`tools.agents"));
        let tool_use = system_prompt
            .find("## Using tool functions via run_typescript")
            .expect("tool-use guidance");
        let current_time = system_prompt.find("## Current time").expect("current time");
        let product_instructions = system_prompt
            .find("Product instructions before dynamic catalogs.")
            .expect("product instructions");
        let connector_inventory = system_prompt
            .find("## Searchable connector groups")
            .expect("connector inventory");
        let skill_catalog = system_prompt
            .rfind("## Skill catalog")
            .expect("skill catalog");
        let knowledge_folders = system_prompt
            .find("## Available knowledge folders")
            .expect("knowledge folders");
        assert!(tool_use < current_time);
        assert!(current_time < product_instructions);
        assert!(product_instructions < skill_catalog);
        assert!(skill_catalog < knowledge_folders);
        assert!(knowledge_folders < connector_inventory);
        assert!(
            system_prompt.contains(
                "## Use-case instructions\n\nProduct instructions before dynamic catalogs."
            )
        );
        let Some(Action::Completion {
            model_input:
                ModelInputUpdate {
                    tool_catalog: ModelToolCatalogUpdate::Replace { tools, .. },
                    ..
                },
            ..
        }) = step.effect
        else {
            panic!("expected a completion effect");
        };
        assert_eq!(
            tools.into_iter().map(|tool| tool.name).collect::<Vec<_>>(),
            [
                "search_tool_functions",
                "run_typescript",
                "read_file",
                "write_file",
                "edit",
                "bash",
                "skill",
            ]
        );
    }

    #[test]
    fn stock_guidance_keeps_generic_intro_autonomy_and_time_guidance() {
        let prompt = prompt_with_research_skill(GuidanceSettings::Stock);

        assert!(prompt.starts_with("You help users get complex tasks done."));
        assert!(prompt.contains("discover additional tools with `search_tool_functions`"));
        assert!(!prompt.contains("You are an expert agent"));
        assert!(prompt.contains("## Autonomy and initiative"));
        assert!(prompt.contains("Do not ask for confirmation before loading skills"));
        assert!(prompt.contains("Do the requested work within the user’s stated scope."));
        assert!(prompt.contains("Clarify missing authorization before taking those actions."));
        assert!(!prompt.contains("When a tool call needs approval"));
        assert!(!prompt.contains("For authorized actions, submit the concrete tool call"));
        assert!(!prompt.contains("## Process"));
        assert!(!prompt.contains("Complete the task using tools as needed."));
        assert!(prompt.contains("call `run_typescript` to read `new Date().toISOString()`"));
        assert!(!prompt.contains("step()"));
        assert!(!prompt.contains("await step"));
        assert!(prompt.contains("proactively call the `skill` tool"));
        assert!(prompt.contains(
            "Load a skill only with `skill`, never by reading its root `SKILL.md` path with `read_file`."
        ));

        assert!(prompt.contains(
            "For unfamiliar tool calls, use this sequence: `best_match` → `details` → `run_typescript`."
        ));
        assert!(prompt.contains(
            "A tool with no group is in the `client` group: call it as `tools.client.<function>`."
        ));
        assert!(!prompt.contains("mode: \"best_match\""));
        assert!(!prompt.contains("all_connector_capabilities"));
        assert!(!prompt.contains("moreCandidatesAvailable"));
    }

    #[test]
    fn system_prompt_without_skills_names_no_skill_tool() {
        for mode in [skills::Mode::WhenConfigured, skills::Mode::Enabled] {
            let mut config = config();
            config.settings.tools.skills = mode;

            let resolved_tools = ResolvedTools::compile(&config).expect("tools resolve");
            let prompt = budgeted_system_prompt(
                &config,
                resolved_tools.tool_group_inventory_prompt_section(),
            );

            assert!(
                resolved_tools
                    .top_level_tools()
                    .iter()
                    .all(|tool| tool.name != "skill"),
                "{mode:?}"
            );
            assert!(!prompt.contains("`skill`"), "{mode:?}");
            assert!(!prompt.contains("## Available Skills"), "{mode:?}");
        }
    }

    #[test]
    fn a_session_without_generic_sections_opens_with_its_instructions() {
        let mut config = config();
        let mut programmatic = serde_json::to_value(&config.settings.tools.programmatic).unwrap();
        programmatic["mode"] = json!("disabled");
        config.settings.tools.programmatic = serde_json::from_value(programmatic).unwrap();
        config.settings.tools.skills = skills::Mode::WhenConfigured;
        config.settings.tools.background_processes = background_processes::Mode::Disabled;
        config.settings.tools.subagents =
            serde_json::from_value(json!({"mode": "disabled"})).unwrap();
        config.system_instructions = "Product instructions.".to_string();

        let resolved_tools = ResolvedTools::compile(&config).expect("tools resolve");
        let prompt = budgeted_system_prompt(
            &config,
            resolved_tools.tool_group_inventory_prompt_section(),
        );

        assert!(
            prompt.starts_with("## Use-case instructions\n\nProduct instructions."),
            "{prompt:?}"
        );
    }

    #[test]
    fn empty_intro_and_autonomy_leave_no_empty_paragraphs() {
        let mut config = config();
        config.settings.prompts.guidance = GuidanceSettings::Custom {
            intro: String::new(),
            autonomy: " \n".to_string(),
        };

        let resolved_tools = ResolvedTools::compile(&config).expect("tools resolve");
        let prompt = budgeted_system_prompt(
            &config,
            resolved_tools.tool_group_inventory_prompt_section(),
        );

        assert!(prompt.starts_with(&format!(
            "Discover additional tools with `search_tool_functions`, and call them using `run_typescript`.\n\n{}",
            config.settings.prompts.programs.tool_use
        )));
        assert!(!prompt.contains("You help users get complex tasks done."));
        assert!(!prompt.contains("## Autonomy and initiative"));
        assert!(!prompt.contains("\n\n\n"));
    }

    #[test]
    fn custom_guidance_is_used_as_written_around_the_capability_pointers() {
        let prompt = prompt_with_research_skill(GuidanceSettings::Custom {
            intro: "Work carefully.".to_string(),
            autonomy: "## Approvals\n\nWait for explicit confirmation.".to_string(),
        });

        assert!(prompt.starts_with(
            "Work carefully.\n\nFind relevant skills with the `skill` tool, discover additional tools with `search_tool_functions`, and call them using `run_typescript`.\n\n## Approvals\n\nWait for explicit confirmation.\n\n"
        ));
        assert!(!prompt.contains("## Autonomy and initiative"));
    }

    #[test]
    fn changing_guidance_rebuilds_the_system_prompt() {
        let current = config();
        let update = |change: &dyn Fn(&mut crate::core::config::HarnessSettings)| {
            let mut settings = current.settings.clone();
            change(&mut settings);
            HarnessConfigUpdate {
                settings: Some(settings),
                ..HarnessConfigUpdate::default()
            }
        };

        assert!(configuration_update_changes_system_prompt(
            &current,
            &update(&|settings| settings.prompts.guidance = GuidanceSettings::Stock)
        ));
        assert!(configuration_update_changes_system_prompt(
            &current,
            &update(&|settings| settings.context.catalogs = CatalogPlacement::Instructions)
        ));
        assert!(!configuration_update_changes_system_prompt(
            &current,
            &update(&|_| {})
        ));
    }

    #[test]
    fn product_instructions_stay_in_the_common_prefix_across_user_catalogs() {
        let prompt_for = |connector_name: &str, skill_name: &str| {
            let mut config = config();
            config.system_instructions = "Stable product instructions.".to_string();
            config.capabilities.tool_groups.push(ToolGroupDefinition {
                name: connector_name.to_string(),
                description: "User-specific connector.".to_string(),
                metadata: None,
                icon_url: None,
                skills: Vec::new(),
                tools: vec![ProvidedToolDefinition {
                    name: "search".to_string(),
                    description: "Search records.".to_string(),
                    input_schema: json!({"type": "object"}),
                    output_schema: None,
                    exposure: ProvidedToolExposure::Programmatic,
                    direct_name: None,
                }],
            });
            config.capabilities.skills.push(SkillDefinition {
                name: skill_name.to_string(),
                description: "User-specific skill.".to_string(),
                path: format!("/skills/{skill_name}/SKILL.md"),
            });
            let resolved_tools = ResolvedTools::compile(&config).expect("tools resolve");
            budgeted_system_prompt(
                &config,
                resolved_tools.tool_group_inventory_prompt_section(),
            )
        };

        let first = prompt_for("calendar", "review");
        let second = prompt_for("mail", "research");
        let product_prefix_end = first
            .find("Stable product instructions.")
            .expect("product instructions")
            + "Stable product instructions.".len();

        assert_eq!(&first[..product_prefix_end], &second[..product_prefix_end]);
        assert_ne!(&first[product_prefix_end..], &second[product_prefix_end..]);
    }

    #[test]
    fn wait_guidance_is_only_rendered_with_background_processes_and_wait() {
        let prompt = |background: bool, wait: bool| {
            let mut config = config();
            if background {
                config.settings.tools.background_processes = BackgroundProcessMode::ENABLED;
            }
            if wait {
                config.settings.tools.model_wait = model_wait::Mode::Enabled {
                    external_input: true,
                };
            }
            let tools = ResolvedTools::compile(&config).expect("tools resolve");
            budgeted_system_prompt(&config, tools.tool_group_inventory_prompt_section())
        };
        let guidance = "until a process ends, call `wait`";

        assert!(!prompt(false, true).contains(guidance));
        assert!(prompt(true, false).contains("## Background processes"));
        assert!(!prompt(true, false).contains(guidance));
        assert!(prompt(true, true).contains(guidance));
        for (background, wait) in [(false, false), (false, true), (true, false), (true, true)] {
            assert!(!prompt(background, wait).contains("tools.self.sleep"));
        }
    }

    #[test]
    fn turning_wait_on_or_off_rebuilds_the_system_prompt() {
        let mut current = config();
        current.settings.tools.background_processes = BackgroundProcessMode::ENABLED;
        let mut settings = current.settings.clone();
        settings.tools.model_wait = model_wait::Mode::Enabled {
            external_input: true,
        };
        let update = HarnessConfigUpdate {
            settings: Some(settings),
            ..HarnessConfigUpdate::default()
        };

        assert!(configuration_update_changes_system_prompt(
            &current, &update
        ));
    }

    #[test]
    fn toggling_bash_descriptions_rebuilds_system_prompt_only_with_background_processes() {
        let mut without_bg = config();
        let mut enabled_settings = without_bg.settings.clone();
        enabled_settings.tools.bash.descriptions =
            crate::core::features::file_system::BashDescriptions::Enabled;
        let enable = HarnessConfigUpdate {
            settings: Some(enabled_settings),
            ..HarnessConfigUpdate::default()
        };
        assert!(!configuration_update_changes_system_prompt(
            &without_bg,
            &enable
        ));

        without_bg.settings.tools.background_processes = BackgroundProcessMode::ENABLED;
        let mut bg_enabled_settings = without_bg.settings.clone();
        bg_enabled_settings.tools.bash.descriptions =
            crate::core::features::file_system::BashDescriptions::Enabled;
        let enable_with_bg = HarnessConfigUpdate {
            settings: Some(bg_enabled_settings),
            ..HarnessConfigUpdate::default()
        };
        assert!(configuration_update_changes_system_prompt(
            &without_bg,
            &enable_with_bg
        ));
    }
}
