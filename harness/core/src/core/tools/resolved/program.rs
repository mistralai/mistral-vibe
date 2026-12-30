use std::collections::BTreeSet;

use serde_json::Value;

use crate::core::config::{
    HarnessConfig, ProvidedToolDefinition, ToolGroupDefinition, ToolGroupMetadata,
};
use crate::core::features::background_processes;
use crate::core::features::file_system;
use crate::core::features::programmatic_tool_calling::{
    ProgrammaticName, TypeScriptTool, direct_tools_prompt, tool_group_inventory_prompt,
};
use crate::core::features::sessions;
use crate::core::features::subagents;
use crate::core::features::tool_discovery::{DiscoveryTool, ToolDiscovery};
use crate::core::step_protocol::ToolDefinition;
use crate::core::tools::command_environment::CommandEnvironment;
use crate::core::tools::external::ToolTarget;
use crate::core::tools::resolved::assembly::{SELF_NAMESPACE, ToolBinding};
use crate::core::tools::resolved::self_tools::program_self_tools;

const SELF_SEARCH_DESCRIPTION: &str = "Tools for bounded agent self-coordination, including sleeping while background work continues.";

#[derive(Clone, Debug, PartialEq)]
pub(super) struct ResolvedProgramTools {
    descriptors: Vec<TypeScriptTool>,
    routes: Vec<(String, ToolTarget)>,
    tool_group_inventory_prompt_section: String,
}

impl ResolvedProgramTools {
    pub(super) fn compile_validated(config: &HarnessConfig) -> (Self, ToolDiscovery) {
        if !config.settings.tools.programmatic.is_enabled() {
            return (
                Self {
                    descriptors: Vec::new(),
                    routes: Vec::new(),
                    tool_group_inventory_prompt_section: String::new(),
                },
                ToolDiscovery::with_capacity(0),
            );
        }
        let accepted = AcceptedProgramGroups::compose(config);
        let offers_discovery = accepted.offers_discovery();
        let skill_groups = accepted.skill_listing_groups(config);
        let mut tool_group_inventory_prompt_section = if offers_discovery {
            render_tool_group_inventory_prompt(
                &accepted,
                &config.settings.prompts.programs.tool_groups,
            )
        } else {
            String::new()
        };
        let tool_count = accepted
            .callable
            .iter()
            .map(|group| group.tools.len())
            .sum::<usize>();
        let mut descriptors = Vec::with_capacity(tool_count);
        let mut routes = Vec::with_capacity(tool_count);
        let mut discovery = ToolDiscovery::with_capacity(tool_count + accepted.notices.len());

        for group in accepted.callable {
            let CallableProgramGroup {
                namespace,
                search_description,
                connector_icon_url,
                tools,
                ..
            } = group;
            for tool in tools {
                let (descriptor, target) = tool.resolve(&namespace);
                discovery.add_tool(DiscoveryTool {
                    namespace: &namespace,
                    name: &descriptor.programmatic_name.name,
                    description: &descriptor.description,
                    input_schema: &descriptor.input_schema,
                    output_schema: descriptor.output_schema.as_ref(),
                    integration_description: &search_description,
                    connector_icon_url: connector_icon_url.as_ref(),
                });
                routes.push((descriptor.name.clone(), target));
                descriptors.push(descriptor);
            }
        }
        let top_level_tools = super::build_top_level_tools(config);
        if offers_discovery
            && let Some(direct_tools) = direct_tools_prompt(
                direct_only_tool_names(
                    &top_level_tools,
                    &super::assembly::direct_routes(config),
                    &routes,
                ),
                &config.settings.prompts.programs.direct_tools,
            )
        {
            if !tool_group_inventory_prompt_section.is_empty() {
                tool_group_inventory_prompt_section.push_str("\n\n");
            }
            tool_group_inventory_prompt_section.push_str(&direct_tools);
        }
        for notice in accepted.notices {
            discovery.add_integration_notice(
                notice.integration_name,
                notice.integration_description,
                notice.connector_id,
            );
        }
        discovery.set_connector_skills(
            &config.settings.prompts.skills.search_note,
            config
                .tool_groups()
                .filter(|group| skill_groups.contains(&group.name)),
        );

        (
            Self {
                descriptors,
                routes,
                tool_group_inventory_prompt_section,
            },
            discovery,
        )
    }

    pub(super) fn descriptors(&self) -> &[TypeScriptTool] {
        &self.descriptors
    }

    pub(super) fn target(&self, runtime_name: &str) -> Option<ToolTarget> {
        self.routes
            .iter()
            .find(|(name, _)| name == runtime_name)
            .map(|(_, target)| target.clone())
    }

    pub(super) fn tool_group_inventory_prompt_section(&self) -> &str {
        &self.tool_group_inventory_prompt_section
    }
}

/// The model's top-level tools that `run_typescript` cannot call, in tool-list order: caller
/// tools with `model_access="direct"` and built-ins such as `wait` and `skill`. A top-level tool
/// without a route, such as `run_typescript` itself, is not one of them.
fn direct_only_tool_names<'a>(
    top_level_tools: &'a [ToolDefinition],
    direct_routes: &'a [(String, ToolTarget)],
    program_routes: &'a [(String, ToolTarget)],
) -> impl Iterator<Item = &'a str> {
    top_level_tools.iter().filter_map(move |tool| {
        let (_, target) = direct_routes
            .iter()
            .find(|(route_name, _)| route_name == &tool.name)?;
        let in_programs = program_routes
            .iter()
            .any(|(_, program_target)| program_target == target);
        (!in_programs).then_some(tool.name.as_str())
    })
}

/// Whether discovery finds more than `self`.
pub(crate) fn offers_discovery(config: &HarnessConfig) -> bool {
    config.settings.tools.programmatic.is_enabled()
        && AcceptedProgramGroups::compose(config).offers_discovery()
}

/// The caller tool groups whose skills `search_tool_functions` lists: those with skills and tools
/// the model can call, in a Session that offers discovery. The skills of another group are in no
/// list, as the tools of a group with only direct tools are not in search results.
pub(crate) fn skill_listing_tool_groups(config: &HarnessConfig) -> BTreeSet<String> {
    if !config.settings.tools.programmatic.is_enabled()
        || config.tool_groups().all(|group| group.skills.is_empty())
    {
        return BTreeSet::new();
    }
    AcceptedProgramGroups::compose(config).skill_listing_groups(config)
}

#[derive(Clone, Debug, PartialEq)]
struct AcceptedProgramGroups {
    callable: Vec<CallableProgramGroup>,
    notices: Vec<IntegrationNotice>,
    listed_notice_names: Vec<String>,
}

impl AcceptedProgramGroups {
    /// The caller's callable groups that have skills.
    fn skill_listing_groups(&self, config: &HarnessConfig) -> BTreeSet<String> {
        if !self.offers_discovery() {
            return BTreeSet::new();
        }
        let callable = self
            .callable
            .iter()
            .map(|group| group.namespace.as_str())
            .collect::<BTreeSet<_>>();
        config
            .tool_groups()
            .filter(|group| !group.skills.is_empty() && callable.contains(group.name.as_str()))
            .map(|group| group.name.clone())
            .collect()
    }

    fn offers_discovery(&self) -> bool {
        self.callable
            .iter()
            .any(|group| group.namespace != SELF_NAMESPACE)
            || !self.listed_notice_names.is_empty()
    }

    fn compose(config: &HarnessConfig) -> Self {
        let provided_groups = config.tool_groups().collect::<Vec<_>>();
        let command_environment = &config.settings.tools.command_environment;
        let mut callable = Vec::new();
        if config.settings.tools.file_system.is_enabled() {
            callable.push(CallableProgramGroup {
                namespace: file_system::NAMESPACE.to_string(),
                prompt: PromptContribution::Listed,
                search_description: file_system::search_description(command_environment),
                connector_icon_url: configured_icon(&provided_groups, file_system::NAMESPACE),
                tools: filesystem_program_tools(
                    command_environment,
                    super::assembly::bash_timeout(config),
                    config.settings.tools.bash.descriptions,
                    config.settings.tools.background_processes.is_enabled(),
                    config.settings.tools.file_system.read_file(),
                ),
            });
        }
        if config.settings.tools.programmatic.offers_sleep() {
            callable.push(CallableProgramGroup {
                namespace: SELF_NAMESPACE.to_string(),
                prompt: PromptContribution::Listed,
                search_description: SELF_SEARCH_DESCRIPTION.to_string(),
                connector_icon_url: configured_icon(&provided_groups, SELF_NAMESPACE),
                tools: program_self_tools(&config.settings.tools)
                    .into_iter()
                    .map(ProgramTool::from_tool_binding)
                    .collect(),
            });
        }
        if config.settings.tools.background_processes.is_enabled() {
            callable.push(CallableProgramGroup {
                namespace: background_processes::NAMESPACE.to_string(),
                prompt: PromptContribution::Listed,
                search_description: background_processes::SEARCH_DESCRIPTION.to_string(),
                connector_icon_url: configured_icon(
                    &provided_groups,
                    background_processes::NAMESPACE,
                ),
                tools: background_process_program_tools(config.settings.tools.bash.descriptions),
            });
        }
        if config.settings.tools.subagents.is_enabled() {
            callable.push(CallableProgramGroup {
                namespace: subagents::NAMESPACE.to_string(),
                prompt: PromptContribution::DedicatedSection,
                search_description: agent_search_description(
                    &config.settings.tools.subagents,
                    &config.settings.prompts.agent_tools,
                ),
                connector_icon_url: configured_icon(&provided_groups, subagents::NAMESPACE),
                tools: subagent_program_tools(
                    &config.settings.tools.subagents,
                    &config.settings.prompts.agent_tools,
                ),
            });
        }
        if config.settings.tools.sessions.is_enabled() {
            callable.push(CallableProgramGroup {
                namespace: sessions::NAMESPACE.to_string(),
                prompt: PromptContribution::Listed,
                search_description: sessions::SEARCH_DESCRIPTION.to_string(),
                connector_icon_url: None,
                tools: super::assembly::session_tools()
                    .into_iter()
                    .map(ProgramTool::from_tool_binding)
                    .collect(),
            });
        }

        let mut notices = Vec::new();
        let mut listed_notice_names = Vec::new();
        for group in provided_groups {
            let tools = group
                .tools
                .iter()
                .filter(|tool| tool.exposure.is_programmatic())
                .map(|tool| provided_program_tool(group, tool))
                .collect::<Vec<_>>();
            if !tools.is_empty() {
                callable.push(CallableProgramGroup {
                    namespace: group.name.clone(),
                    prompt: PromptContribution::Listed,
                    search_description: search_description(
                        command_environment,
                        &group.name,
                        &group.description,
                    ),
                    connector_icon_url: group.icon_url.clone(),
                    tools,
                });
                continue;
            }
            let connector_id = group.metadata.as_ref().map(|metadata| match metadata {
                ToolGroupMetadata::Connector { connector_id } => connector_id.clone(),
            });
            if !group.description.trim().is_empty() || connector_id.is_some() {
                if !group.tools.iter().any(|tool| tool.exposure.is_direct()) {
                    listed_notice_names.push(group.name.clone());
                }
                notices.push(IntegrationNotice {
                    integration_name: group.name.clone(),
                    integration_description: group.description.clone(),
                    connector_id,
                });
            }
        }

        Self {
            callable,
            notices,
            listed_notice_names,
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
struct CallableProgramGroup {
    namespace: String,
    prompt: PromptContribution,
    search_description: String,
    connector_icon_url: Option<String>,
    tools: Vec<ProgramTool>,
}

#[derive(Clone, Debug, PartialEq)]
enum PromptContribution {
    Listed,
    DedicatedSection,
}

#[derive(Clone, Debug, PartialEq)]
struct IntegrationNotice {
    integration_name: String,
    integration_description: String,
    connector_id: Option<String>,
}

#[derive(Clone, Debug, PartialEq)]
struct ProgramTool {
    runtime_name: String,
    function_name: String,
    description: String,
    input_schema: Value,
    output_schema: Option<Value>,
    target: ToolTarget,
}

impl ProgramTool {
    fn from_tool_binding(tool: ToolBinding) -> Self {
        let TypeScriptTool {
            name,
            programmatic_name,
            description,
            input_schema,
            output_schema,
            runtime_builtin: _,
        } = tool.descriptor;
        Self {
            runtime_name: name,
            function_name: programmatic_name.name,
            description,
            input_schema,
            output_schema,
            target: tool.target,
        }
    }

    fn resolve(self, namespace: &str) -> (TypeScriptTool, ToolTarget) {
        (
            TypeScriptTool {
                name: self.runtime_name,
                programmatic_name: ProgrammaticName {
                    namespace: namespace.to_string(),
                    name: self.function_name,
                },
                description: self.description,
                input_schema: self.input_schema,
                output_schema: self.output_schema,
                runtime_builtin: match self.target {
                    ToolTarget::RuntimeBuiltin { name } => Some(name),
                    ToolTarget::Provided { .. } => None,
                },
            },
            self.target,
        )
    }
}

fn filesystem_program_tools(
    environment: &CommandEnvironment,
    timeout: file_system::BashTimeout,
    descriptions: file_system::BashDescriptions,
    background: bool,
    read_file: file_system::ReadFileSupport,
) -> Vec<ProgramTool> {
    let exposure = file_system::Exposure::Programmatic;
    file_system::exposed_tools(
        environment,
        timeout,
        descriptions,
        background,
        read_file,
        exposure,
    )
    .into_iter()
    .map(|spec| {
        let function_name = spec.direct_name.to_string();
        ProgramTool {
            runtime_name: function_name.clone(),
            function_name,
            description: spec.description,
            input_schema: spec.input_schema,
            output_schema: Some(spec.output_schema),
            target: ToolTarget::RuntimeBuiltin {
                name: spec.name.runtime_tool(),
            },
        }
    })
    .collect()
}

fn background_process_program_tools(
    descriptions: file_system::BashDescriptions,
) -> Vec<ProgramTool> {
    background_processes::tools(descriptions)
        .into_iter()
        .map(|spec| ProgramTool {
            runtime_name: spec.name.sandbox_name().to_string(),
            function_name: spec.name.function_name().to_string(),
            description: spec.description.to_string(),
            input_schema: spec.input_schema,
            output_schema: Some(spec.output_schema),
            target: ToolTarget::RuntimeBuiltin {
                name: spec.name.runtime_tool(),
            },
        })
        .collect()
}

fn subagent_program_tools(
    mode: &subagents::Mode,
    prompts: &subagents::Prompts,
) -> Vec<ProgramTool> {
    subagents::tools(mode, prompts)
        .into_iter()
        .filter(|spec| mode.supports(spec.name))
        .map(|spec| ProgramTool {
            runtime_name: spec.name.sandbox_name().to_string(),
            function_name: spec.name.function_name().to_string(),
            description: spec.description.to_string(),
            input_schema: spec.input_schema,
            output_schema: Some(spec.output_schema),
            target: ToolTarget::RuntimeBuiltin {
                name: spec.name.runtime_tool(),
            },
        })
        .collect()
}

fn provided_program_tool(
    group: &ToolGroupDefinition,
    tool: &ProvidedToolDefinition,
) -> ProgramTool {
    ProgramTool {
        runtime_name: group.runtime_name(tool),
        function_name: tool.name.clone(),
        description: tool.description.clone(),
        input_schema: tool.input_schema.clone(),
        output_schema: tool.output_schema.clone(),
        target: ToolTarget::Provided {
            group_name: group.name.clone(),
            tool_name: tool.name.clone(),
        },
    }
}

fn configured_icon(groups: &[&ToolGroupDefinition], namespace: &str) -> Option<String> {
    groups
        .iter()
        .find(|group| group.name == namespace)
        .and_then(|group| group.icon_url.clone())
}

/// The `tools.agents` description in tool search: a line only for each operation the agent has,
/// so the model reads about no function it cannot call.
fn agent_search_description(mode: &subagents::Mode, prompts: &subagents::Prompts) -> String {
    use subagents::ToolName;

    if !mode.can_spawn() {
        return prompts.messaging_search_description.clone();
    }
    if mode.at_depth_limit() {
        let mut description = prompts.messaging_search_description.clone();
        for (operation, text) in [
            (ToolName::Interrupt, &prompts.search_interrupt),
            (ToolName::List, &prompts.search_list),
        ] {
            if mode.supports(operation) {
                description.push_str("\n- ");
                description.push_str(text);
            }
        }
        return description;
    }
    let spawn = if mode.can_list_configs() {
        &prompts.search_spawn_with_list_configs
    } else {
        &prompts.search_spawn
    };
    let lines: [&[(ToolName, &String)]; 4] = [
        &[(ToolName::Spawn, spawn)],
        &[(ToolName::SendMessage, &prompts.search_send_message)],
        &[(ToolName::Interrupt, &prompts.search_interrupt)],
        &[
            (ToolName::List, &prompts.search_list),
            (ToolName::ListConfigs, &prompts.search_list_configs),
        ],
    ];
    let mut description = prompts.search_description.clone();
    for line in lines {
        let parts = line
            .iter()
            .filter(|(operation, _)| mode.supports(*operation))
            .map(|(_, text)| text.as_str())
            .collect::<Vec<_>>();
        if !parts.is_empty() {
            description.push_str("\n- ");
            description.push_str(&parts.join(" "));
        }
    }
    description
}

fn search_description(
    environment: &CommandEnvironment,
    namespace: &str,
    provided_description: &str,
) -> String {
    match namespace {
        file_system::NAMESPACE => return file_system::search_description(environment),
        background_processes::NAMESPACE => {
            return background_processes::SEARCH_DESCRIPTION.to_string();
        }
        SELF_NAMESPACE => SELF_SEARCH_DESCRIPTION,
        _ => provided_description,
    }
    .to_string()
}

fn render_tool_group_inventory_prompt(groups: &AcceptedProgramGroups, template: &str) -> String {
    tool_group_inventory_prompt(
        groups
            .callable
            .iter()
            .filter_map(|group| match &group.prompt {
                PromptContribution::Listed => Some(group.namespace.as_str()),
                PromptContribution::DedicatedSection => None,
            })
            .chain(groups.listed_notice_names.iter().map(String::as_str)),
        template,
    )
}
