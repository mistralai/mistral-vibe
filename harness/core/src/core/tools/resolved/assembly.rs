//! Cross-feature assembly for the tools available in one accepted session
//! configuration.

use std::collections::BTreeSet;

use crate::core::config::{HarnessConfig, ImageDeliveryMode, ToolSettings};
use crate::core::features::background_processes;
use crate::core::features::file_system;
use crate::core::features::programmatic_tool_calling::{ProgrammaticName, TypeScriptTool};
use crate::core::features::sessions;
use crate::core::features::sign_in;
use crate::core::features::skills;
use crate::core::features::subagents;
use crate::core::hooks::{HookToolKey, HookToolTarget};
use crate::core::step_protocol::ToolDefinition;
use crate::core::tools::command_environment::CommandEnvironment;
use crate::core::tools::external::ToolTarget;
use crate::core::tools::external::provided_tool_qualified_name;
use crate::core::tools::resolved::self_tools::self_tools;

pub(crate) const SELF_NAMESPACE: &str = "self";

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ToolBinding {
    pub descriptor: TypeScriptTool,
    pub target: ToolTarget,
}

pub(crate) fn direct_routes(config: &HarnessConfig) -> Vec<(String, ToolTarget)> {
    let mut routes = file_system_specs(config)
        .into_iter()
        .map(|spec| {
            (
                spec.direct_name.to_string(),
                ToolTarget::RuntimeBuiltin {
                    name: spec.name.runtime_tool(),
                },
            )
        })
        .collect::<Vec<_>>();
    if crate::core::features::model_wait::is_offered(&config.settings.tools) {
        routes.push((
            "wait".to_string(),
            ToolTarget::RuntimeBuiltin {
                name: crate::core::tools::external::RuntimeBuiltinToolName::SelfWait,
            },
        ));
    }
    if !config.settings.tools.skills.is_disabled() {
        let skill_name = skills::ToolName::Read;
        routes.push((
            skill_name.direct_name().to_string(),
            ToolTarget::RuntimeBuiltin {
                name: skill_name.runtime_tool(),
            },
        ));
    }
    routes.extend(sign_in::offered(config).into_iter().map(|name| {
        (
            name.direct_name().to_string(),
            ToolTarget::RuntimeBuiltin {
                name: name.runtime_tool(),
            },
        )
    }));
    routes.extend(config.tool_groups().flat_map(|group| {
        group
            .tools
            .iter()
            .filter(|tool| tool.exposure.is_direct())
            .map(|tool| {
                (
                    tool.direct_function_name().to_string(),
                    ToolTarget::Provided {
                        group_name: group.name.clone(),
                        tool_name: tool.name.clone(),
                    },
                )
            })
    }));
    routes
}

/// The file system tool specs the Session exposes, or none when disabled.
fn file_system_specs(config: &HarnessConfig) -> Vec<file_system::ToolSpec> {
    if !config.settings.tools.file_system.is_enabled() {
        return Vec::new();
    }
    file_system::exposed_tools(
        &config.settings.tools.command_environment,
        bash_timeout(config),
        config.settings.tools.bash.descriptions,
        config.settings.tools.background_processes.is_enabled(),
        direct_read_file_support(config),
        file_system::Exposure::Direct,
    )
}

pub(super) fn bash_timeout(config: &HarnessConfig) -> file_system::BashTimeout {
    file_system::BashTimeout::from_settings(config.settings.tools.bash_timeout.as_ref())
}

/// A model without image input would only receive `[Image]`, so the direct
/// `read_file` description leaves the `native` image sentence out for it.
fn direct_read_file_support(config: &HarnessConfig) -> file_system::ReadFileSupport {
    let support = config.settings.tools.file_system.read_file();
    let shows_images = config
        .settings
        .context
        .effective_image_delivery()
        .agent
        .mode
        == ImageDeliveryMode::Native;
    if support.images == file_system::ReadFileImages::Native && !shows_images {
        return file_system::ReadFileSupport {
            images: file_system::ReadFileImages::Unsupported,
            ..support
        };
    }
    support
}

fn session_filesystem_tools(config: &HarnessConfig) -> Vec<ToolBinding> {
    if !config.settings.tools.file_system.is_enabled() {
        return Vec::new();
    }
    filesystem_tools(
        &config.settings.tools.command_environment,
        bash_timeout(config),
        config.settings.tools.bash.descriptions,
        config.settings.tools.background_processes.is_enabled(),
        direct_read_file_support(config),
    )
}

fn filesystem_tools(
    environment: &CommandEnvironment,
    timeout: file_system::BashTimeout,
    descriptions: file_system::BashDescriptions,
    background: bool,
    read_file: file_system::ReadFileSupport,
) -> Vec<ToolBinding> {
    let exposure = file_system::Exposure::Direct;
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
        let name = spec.direct_name;
        ToolBinding {
            descriptor: TypeScriptTool {
                name: name.to_string(),
                programmatic_name: ProgrammaticName {
                    namespace: file_system::NAMESPACE.to_string(),
                    name: name.to_string(),
                },
                description: spec.description,
                input_schema: spec.input_schema,
                output_schema: Some(spec.output_schema),
                runtime_builtin: Some(spec.name.runtime_tool()),
            },
            target: ToolTarget::RuntimeBuiltin {
                name: spec.name.runtime_tool(),
            },
        }
    })
    .collect()
}

fn subagent_tools(mode: &subagents::Mode, prompts: &subagents::Prompts) -> Vec<ToolBinding> {
    subagents::tools(mode, prompts)
        .into_iter()
        .filter(|spec| mode.supports(spec.name))
        .map(|spec| ToolBinding {
            descriptor: TypeScriptTool {
                name: spec.name.sandbox_name().to_string(),
                programmatic_name: ProgrammaticName {
                    namespace: subagents::NAMESPACE.to_string(),
                    name: spec.name.function_name().to_string(),
                },
                description: spec.description.to_string(),
                input_schema: spec.input_schema,
                output_schema: Some(spec.output_schema),
                runtime_builtin: Some(spec.name.runtime_tool()),
            },
            target: ToolTarget::RuntimeBuiltin {
                name: spec.name.runtime_tool(),
            },
        })
        .collect()
}

fn background_process_tools(descriptions: file_system::BashDescriptions) -> Vec<ToolBinding> {
    background_processes::tools(descriptions)
        .into_iter()
        .map(|spec| ToolBinding {
            descriptor: TypeScriptTool {
                name: spec.name.sandbox_name().to_string(),
                programmatic_name: ProgrammaticName {
                    namespace: background_processes::NAMESPACE.to_string(),
                    name: spec.name.function_name().to_string(),
                },
                description: spec.description.to_string(),
                input_schema: spec.input_schema,
                output_schema: Some(spec.output_schema),
                runtime_builtin: Some(spec.name.runtime_tool()),
            },
            target: ToolTarget::RuntimeBuiltin {
                name: spec.name.runtime_tool(),
            },
        })
        .collect()
}

pub(super) fn session_tools() -> Vec<ToolBinding> {
    sessions::tools()
        .into_iter()
        .map(|spec| ToolBinding {
            descriptor: TypeScriptTool {
                name: spec.name.sandbox_name().to_string(),
                programmatic_name: ProgrammaticName {
                    namespace: sessions::NAMESPACE.to_string(),
                    name: spec.name.function_name().to_string(),
                },
                description: spec.description.to_string(),
                input_schema: spec.input_schema,
                output_schema: Some(spec.output_schema),
                runtime_builtin: Some(spec.name.runtime_tool()),
            },
            target: ToolTarget::RuntimeBuiltin {
                name: spec.name.runtime_tool(),
            },
        })
        .collect()
}

fn skill_tool() -> ToolBinding {
    let spec = skills::tool();
    ToolBinding {
        descriptor: TypeScriptTool {
            name: spec.name.direct_name().to_string(),
            programmatic_name: ProgrammaticName {
                namespace: skills::NAMESPACE.to_string(),
                name: spec.name.function_name().to_string(),
            },
            description: spec.description.to_string(),
            input_schema: spec.input_schema,
            output_schema: Some(spec.output_schema),
            runtime_builtin: Some(spec.name.runtime_tool()),
        },
        target: ToolTarget::RuntimeBuiltin {
            name: spec.name.runtime_tool(),
        },
    }
}

/// The built-in top-level tools, each under a name of `reserved_direct_names`. A new built-in is
/// offered to programs under its namespace, not as a new top-level tool here.
pub(crate) fn builtin_direct_tools(config: &HarnessConfig) -> Vec<ToolDefinition> {
    let mut tools = Vec::new();
    if crate::core::features::model_wait::is_offered(&config.settings.tools) {
        tools.push(crate::core::features::model_wait::tool(
            config.settings.tools.max_wait_ms,
            &config.settings.prompts.wait_description,
        ));
    }
    tools.extend(
        session_filesystem_tools(config)
            .into_iter()
            .map(|tool| ToolDefinition {
                name: tool.descriptor.name,
                description: tool.descriptor.description,
                parameters: tool.descriptor.input_schema,
            }),
    );
    if let Some(spec) = skills::direct_tool(config) {
        tools.push(ToolDefinition {
            name: spec.name.direct_name().to_string(),
            description: spec.description,
            parameters: spec.input_schema,
        });
    }
    tools.extend(sign_in::direct_tools(config));
    tools
}

/// The namespaces reserved for built-in tools, which no caller tool group can take.
///
/// This list does not grow: a new built-in goes into one of these namespaces, never a new one.
/// A new feature's program functions can go under `self` or `builtin`, as
/// `builtin.<feature>_<function>`: program namespaces are one level deep. Later releases restore
/// a caller's saved configuration, and a namespace added here would refuse every saved
/// configuration whose tool group took that name. The Python runtime mirrors the fixed part as
/// `ALWAYS_RESERVED_TOOL_NAMESPACES`.
pub(crate) const RESERVED_TOOL_NAMESPACES: [&str; 6] = [
    SELF_NAMESPACE,
    sign_in::RESERVED_GROUP_NAME,
    file_system::NAMESPACE,
    skills::NAMESPACE,
    background_processes::NAMESPACE,
    subagents::NAMESPACE,
];

/// The tool group names a caller cannot take. `sessions` stays free while the session tools are
/// disabled, so a caller's own `sessions` group keeps working. The list does not grow (see
/// `RESERVED_TOOL_NAMESPACES`).
pub(crate) fn reserved_namespaces(tools: &ToolSettings) -> impl Iterator<Item = &'static str> {
    RESERVED_TOOL_NAMESPACES
        .into_iter()
        .chain(tools.sessions.is_enabled().then_some(sessions::NAMESPACE))
}

pub(crate) fn is_reserved_namespace(tools: &ToolSettings, name: &str) -> bool {
    reserved_namespaces(tools).any(|reserved| reserved == name)
}

/// Direct names a caller tool cannot take, besides those of programs and tool discovery.
/// `skill` stays free while skills are disabled, so a caller can declare its own; a Session
/// that may gain skills later keeps it reserved.
///
/// This list does not grow: a new built-in takes a namespaced name (`namespace.function` in
/// programs), never a new bare one. Later releases restore a caller's saved configuration, and
/// a bare name added here would refuse every saved configuration whose direct tool took it.
pub(crate) fn reserved_direct_names(
    environment: &CommandEnvironment,
    skill_mode: skills::Mode,
) -> impl Iterator<Item = &'static str> {
    file_system::direct_names(environment)
        .chain(background_processes::sandbox_names())
        .chain((!skill_mode.is_disabled()).then_some(skills::ToolName::Read.direct_name()))
        .chain(sign_in::direct_names())
        .chain(["sleep", "wait"])
}

/// Hookable tool identities used by Runtime hook-selector planning.
///
/// Feature modules remain the source of built-in identities and availability.
pub(crate) fn hook_tool_catalog(config: &HarnessConfig) -> Vec<HookToolKey> {
    let mut tools = session_filesystem_tools(config);
    if config.settings.tools.programmatic.offers_sleep() {
        tools.extend(self_tools(config.settings.tools.programmatic.max_sleep_ms));
    }
    // Present unless skills are disabled, unlike the model-facing list: a hook scoped to
    // `skill` must not disappear from the catalogue just because the project has not
    // declared a skill yet.
    if !config.settings.tools.skills.is_disabled() {
        tools.push(skill_tool());
    }
    if config.settings.tools.background_processes.is_enabled() {
        tools.extend(background_process_tools(
            config.settings.tools.bash.descriptions,
        ));
    }
    if config.settings.tools.subagents.is_enabled() {
        tools.extend(subagent_tools(
            &config.settings.tools.subagents,
            &config.settings.prompts.agent_tools,
        ));
    }
    if config.settings.tools.sessions.is_enabled() {
        tools.extend(session_tools());
    }
    let mut keys = tools
        .into_iter()
        .map(|tool| tool.target.hook_tool_key())
        .collect::<BTreeSet<_>>();
    if crate::core::features::model_wait::is_offered(&config.settings.tools) {
        keys.insert(
            ToolTarget::RuntimeBuiltin {
                name: crate::core::tools::external::RuntimeBuiltinToolName::SelfWait,
            }
            .hook_tool_key(),
        );
    }
    keys.extend(sign_in::offered(config).into_iter().map(|name| {
        ToolTarget::RuntimeBuiltin {
            name: name.runtime_tool(),
        }
        .hook_tool_key()
    }));
    keys.extend(config.tool_groups().flat_map(|group| {
        group.tools.iter().map(|tool| HookToolKey {
            target: HookToolTarget::Provided,
            qualified_name: provided_tool_qualified_name(&group.name, &tool.name),
        })
    }));
    keys.into_iter().collect()
}

/// Every built-in except the file system ones. Subagent tools are listed even
/// when the session has them off; `conversation_forking` follows the session,
/// so a pre-tool hook's result is checked against the spawn schema the model
/// was offered.
pub(super) fn non_filesystem_runtime_builtin_tools(
    max_sleep_ms: u64,
    conversation_forking: bool,
    descriptions: file_system::BashDescriptions,
) -> Vec<ToolBinding> {
    let mut tools = subagent_tools(
        &subagents::Mode::enabled().with_conversation_forking(conversation_forking),
        &crate::core::prompt::PromptSettings::default().agent_tools,
    );
    tools.extend(self_tools(max_sleep_ms));
    tools.push(skill_tool());
    tools.extend(background_process_tools(descriptions));
    tools.extend(session_tools());
    tools
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::capabilities::{HarnessCapabilitySet, PluginContextDefinition};
    use crate::core::features::tool_discovery::{SearchMode, SearchRequest};
    use crate::core::tools::external::RuntimeBuiltinToolName;
    use crate::core::tools::resolved::testing::*;
    use serde_json::json;

    ///
    /// *Prepare*: Build the Core-owned top-level tool catalog.
    /// *Do*: Select the model-visible `edit` definition.
    /// *Assert*: The exact structured example and every argument's search semantics reach the
    /// model-facing definition.
    ///
    #[test]
    fn edit_direct_tool_exposes_exact_argument_guidance() {
        // Prepare
        let tools = builtin_direct_tools(&config());

        // Do
        let tool = tools
            .iter()
            .find(|tool| tool.name == "edit")
            .expect("Core exposes edit directly");

        // Assert
        assert_eq!(
            tool.description,
            r#"Exact string replacement in a file.

Read the current file first. `old_string` must match exactly, including whitespace and indentation. Line endings don't need to match: the file keeps its own. With `replace_all=false` (the default), `old_string` must occur exactly once; set `replace_all=true` only to replace every occurrence. If an edit fails, re-read the file before retrying.

Example:
{"file_path":"src/config.ts","old_string":"const mode = \"old\";","new_string":"const mode = \"new\";","replace_all":false}"#
        );
        assert_eq!(
            tool.parameters["required"],
            json!(["file_path", "old_string", "new_string"])
        );
        assert_eq!(
            tool.parameters["properties"]["file_path"]["description"],
            "Path to the existing text file to edit. Use `file_path`; `path` is not accepted."
        );
        assert_eq!(
            tool.parameters["properties"]["old_string"]["description"],
            "Exact text to find, including whitespace and indentation. It must occur exactly once unless `replace_all` is true."
        );
        assert_eq!(
            tool.parameters["properties"]["new_string"]["description"],
            "Exact replacement text for `old_string`. It may be empty to delete the matched text, but it must differ from `old_string`."
        );
        assert_eq!(
            tool.parameters["properties"]["replace_all"]["description"],
            "When false (the default), replace the single `old_string` match. When true, replace every occurrence of `old_string`."
        );
        assert!(tool.parameters["properties"].get("content").is_none());
    }

    ///
    /// *Prepare*: A Unix configuration with background processes disabled, then enabled.
    /// *Do*: Select the model-visible `bash` definition from each.
    /// *Assert*: Only the enabled configuration tells the model to start long work in
    /// the background, in the description and in `timeout_seconds`.
    ///
    #[test]
    fn bash_advises_backgrounding_only_when_background_processes_are_enabled() {
        // Prepare
        let mut config = config();
        config.settings.tools.background_processes = BackgroundProcessMode::Disabled;
        let mut background = config.clone();
        background.settings.tools.background_processes = BackgroundProcessMode::ENABLED;

        // Do
        let bash = |config: &HarnessConfig| {
            builtin_direct_tools(config)
                .into_iter()
                .find(|tool| tool.name == "bash")
                .expect("Unix exposes bash")
        };
        let (foreground, background) = (bash(&config), bash(&background));

        // Assert
        for (tool, advised) in [(&foreground, false), (&background, true)] {
            let timeout = tool.parameters["properties"]["timeout_seconds"]["description"]
                .as_str()
                .expect("the timeout is described");
            assert_eq!(tool.description.contains("tools.process.start"), advised);
            assert_eq!(timeout.contains("tools.process.start"), advised);
        }
    }

    ///
    /// *Prepare*: Sessions that declare extracted document text with native images, and the
    /// text found in images alone.
    /// *Do*: Compile their tools and select the direct `read_file` definition and the
    /// `tools.file_system.read_file` declaration.
    /// *Assert*: Each description adds one sentence per declared value, documents first, and
    /// the declaration a program calls says that an image returns its media type and size.
    ///
    #[test]
    fn declared_read_file_support_extends_the_read_file_descriptions() {
        // Prepare
        let with_read_file = |read_file: file_system::ReadFileSupport| {
            let mut config = config();
            config.settings.tools.file_system = file_system::Mode::Enabled { read_file };
            config
        };
        let documents_and_native_images = with_read_file(file_system::ReadFileSupport {
            documents: file_system::ReadFileDocuments::ExtractedText,
            images: file_system::ReadFileImages::Native,
        });
        let image_text = with_read_file(file_system::ReadFileSupport {
            images: file_system::ReadFileImages::ExtractedText,
            ..Default::default()
        });

        // Do
        let descriptions = |config: &HarnessConfig| {
            let tools = crate::core::tools::resolved::ResolvedTools::compile(config)
                .expect("the configuration compiles");
            let direct = tools
                .top_level_tools()
                .iter()
                .find(|tool| tool.name == "read_file")
                .expect("Core exposes read_file directly")
                .description
                .clone();
            let programmatic = tools
                .program_descriptors()
                .iter()
                .find(|tool| {
                    tool.programmatic_name.namespace == file_system::NAMESPACE
                        && tool.programmatic_name.name == "read_file"
                })
                .expect("Core declares tools.file_system.read_file")
                .description
                .clone();
            (direct, programmatic)
        };
        let documents_and_native_images = descriptions(&documents_and_native_images);
        let image_text = descriptions(&image_text);

        // Assert
        let text = "Read a text file with optional zero-based line `offset` and line `limit`. If `was_truncated` is true, continue at `next_offset` if numeric, stop if null, or use `offset + lines_read` if the field is absent. Advancing skips the rest of a cut line. Past EOF, expect empty text or an error. Some runtimes reject directories; others list up to 500 entries per call, marking subdirectories with `/`.";
        let documents = "PDF, Word, PowerPoint, and email files return their extracted text.";
        assert_eq!(
            documents_and_native_images,
            (
                format!(
                    "{text} {documents} An image file returns the image itself. `offset` and `limit` do not apply to an image file."
                ),
                format!(
                    "{text} {documents} An image file returns its media type and size. `offset` and `limit` do not apply to an image file."
                ),
            )
        );
        let image_text_description =
            format!("{text} An image file returns only the text found in the image.");
        assert_eq!(
            image_text,
            (image_text_description.clone(), image_text_description)
        );
    }

    ///
    /// *Prepare*: Every built-in tool, and tool settings with every feature that reserves a
    /// namespace turned on. A new built-in, or a namespace reserved behind a setting, is added
    /// here.
    /// *Do*: Collect the namespaces of the built-in tools, and the tool group names a caller
    /// cannot take.
    /// *Assert*: Both are the pinned built-in namespaces, so a new built-in cannot take a
    /// namespace that a caller's saved tool group may hold.
    ///
    #[test]
    fn built_in_namespaces_stay_closed() {
        // Prepare
        let bindings = filesystem_tools(
            &CommandEnvironment::Unix,
            file_system::BashTimeout::default(),
            file_system::BashDescriptions::Enabled,
            true,
            file_system::ReadFileSupport::default(),
        )
        .into_iter()
        .chain(self_tools(30_000))
        .chain(std::iter::once(skill_tool()))
        .chain(background_process_tools(
            file_system::BashDescriptions::Enabled,
        ))
        .chain(subagent_tools(
            &subagents::Mode::enabled(),
            &crate::core::prompt::PromptSettings::default().agent_tools,
        ))
        .chain(session_tools())
        .collect::<Vec<_>>();
        let mut stable_ids = BTreeSet::new();
        let mut namespaces = BTreeSet::new();
        for binding in &bindings {
            let stable_id = binding.target.hook_tool_key().qualified_name;
            assert!(
                stable_ids.insert(stable_id.clone()),
                "duplicate built-in ID {stable_id}"
            );
            namespaces.insert(stable_id.split('.').next().unwrap().to_string());
            namespaces.insert(binding.descriptor.programmatic_name.namespace.clone());
        }
        for name in sign_in::ToolName::ALL {
            let stable_id = name.runtime_tool().as_str();
            assert!(stable_ids.insert(stable_id.to_string()));
            namespaces.insert(stable_id.split('.').next().unwrap().to_string());
        }

        let mut tools = crate::core::testing::config().settings.tools;
        tools.sessions = sessions::Mode::Enabled;
        let pinned = BTreeSet::from([
            "agents",
            "builtin",
            "file_system",
            "process",
            "self",
            "sessions",
            "skill",
        ]);

        // Do
        let reserved = reserved_namespaces(&tools).collect::<BTreeSet<_>>();

        // Assert
        assert_eq!(
            reserved, pinned,
            "put a new built-in in an existing namespace: a new namespace refuses the saved \
             configurations of callers whose tool groups took it"
        );
        assert_eq!(
            namespaces
                .iter()
                .map(String::as_str)
                .collect::<BTreeSet<_>>(),
            pinned,
            "every built-in tool's namespace is reserved"
        );
    }

    ///
    /// *Prepare*: Disable optional process and subagent tools in an otherwise empty configuration.
    /// *Do*: Build the Core hook-tool catalog, then enable both optional features and wait, and rebuild it.
    /// *Assert*: Always-available tools remain stable and optional tools follow their settings.
    ///
    #[test]
    fn hook_tool_catalog_uses_core_feature_availability() {
        // Prepare
        let mut config = config();
        config.settings.tools.background_processes = BackgroundProcessMode::Disabled;
        config.settings.tools.subagents = SubagentMode::Disabled;
        config.settings.tools.sessions = sessions::Mode::Disabled;

        // Do
        let baseline = hook_tool_catalog(&config);
        config.settings.tools.background_processes = BackgroundProcessMode::ENABLED;
        config.settings.tools.subagents = SubagentMode::enabled();
        config.settings.tools.model_wait =
            serde_json::from_value(serde_json::json!({"mode": "enabled"})).unwrap();
        config.settings.tools.sessions = sessions::Mode::Enabled;
        let enabled = hook_tool_catalog(&config);

        // Assert
        assert_eq!(
            baseline,
            vec![
                HookToolKey {
                    target: HookToolTarget::SelfTool,
                    qualified_name: "self.sleep".to_string(),
                },
                HookToolKey {
                    target: HookToolTarget::Filesystem,
                    qualified_name: "file_system.bash".to_string(),
                },
                HookToolKey {
                    target: HookToolTarget::Filesystem,
                    qualified_name: "file_system.edit".to_string(),
                },
                HookToolKey {
                    target: HookToolTarget::Filesystem,
                    qualified_name: "file_system.read_file".to_string(),
                },
                HookToolKey {
                    target: HookToolTarget::Filesystem,
                    qualified_name: "file_system.write_file".to_string(),
                },
                HookToolKey {
                    target: HookToolTarget::Skill,
                    qualified_name: "skill.read".to_string(),
                },
            ]
        );
        for expected in [
            "process.start",
            "process.output",
            "process.write",
            "process.list",
            "process.stop",
            "agents.list",
            "agents.spawn",
            "agents.send_message",
            "agents.interrupt",
            "self.wait",
        ] {
            assert!(enabled.iter().any(|key| key.qualified_name == expected));
        }
        for expected in ["sessions.list", "sessions.read"] {
            assert!(enabled.contains(&HookToolKey {
                target: HookToolTarget::Session,
                qualified_name: expected.to_string(),
            }));
        }
    }

    ///
    /// *Prepare*: Configure one root-provided tool and one plugin-provided tool.
    /// *Do*: Build the Core hook-tool catalog.
    /// *Assert*: Both provided tools appear as deterministically ordered exact identities.
    ///
    #[test]
    fn hook_tool_catalog_includes_root_and_plugin_provided_tools() {
        // Prepare
        let mut config = config();
        config.capabilities.tool_groups = vec![programmatic_group(
            "calendar",
            "Calendar tools",
            [("list_events", "List events".to_string())],
        )];
        config.plugins = vec![PluginContextDefinition {
            name: "productivity".to_string(),
            description: "Productivity plugin".to_string(),
            path: "/plugins/productivity".to_string(),
            capabilities: HarnessCapabilitySet {
                tool_groups: vec![programmatic_group(
                    "productivity",
                    "Productivity tools",
                    [("lookup", "Look up data".to_string())],
                )],
                ..HarnessCapabilitySet::default()
            },
        }];

        // Do
        let provided = hook_tool_catalog(&config)
            .into_iter()
            .filter(|key| key.target == HookToolTarget::Provided)
            .collect::<Vec<_>>();

        // Assert
        assert_eq!(
            provided,
            vec![
                HookToolKey {
                    target: HookToolTarget::Provided,
                    qualified_name: "calendar.list_events".to_string(),
                },
                HookToolKey {
                    target: HookToolTarget::Provided,
                    qualified_name: "productivity.lookup".to_string(),
                },
            ]
        );
    }

    #[test]
    fn runtime_builtin_names_round_trip_through_their_live_wire_encoding() {
        // Prepare
        let names = file_system::runtime_contracts(
            file_system::BashTimeout::default(),
            file_system::BashDescriptions::Disabled,
        )
        .into_iter()
        .map(|contract| contract.name)
        .chain(
            non_filesystem_runtime_builtin_tools(
                30_000,
                false,
                file_system::BashDescriptions::Disabled,
            )
            .into_iter()
            .map(|tool| match tool.target {
                ToolTarget::RuntimeBuiltin { name } => name,
                ToolTarget::Provided { .. } => {
                    unreachable!("resolved built-in tools contain no provided tools")
                }
            }),
        )
        .collect::<Vec<_>>();

        // Do
        let round_tripped = names
            .iter()
            .map(|name| {
                let encoded = serde_json::to_string(name).unwrap();
                serde_json::from_str::<RuntimeBuiltinToolName>(&encoded).unwrap()
            })
            .collect::<Vec<_>>();

        // Assert
        assert_eq!(round_tripped, names);
    }

    ///
    /// *Prepare*: An agent that can create children, and a child that can only send messages.
    /// *Do*: Search for "agents" in best_match mode in each.
    /// *Assert*: The parent's `tools.agents` guidance gives the `spawn` fields; the child's keeps
    /// the short description, without operations it cannot call.
    ///
    #[test]
    fn agents_guidance_describes_spawn_only_to_an_agent_that_can_spawn() {
        // Prepare
        let mut parent = config();
        parent.settings.tools.subagents = SubagentMode::enabled();
        let mut child = config();
        child.settings.tools.subagents =
            serde_json::from_value(json!({"mode": "enabled", "operations": ["send_message"]}))
                .unwrap();

        // Do
        let [parent, child] = [&parent, &child].map(|config| {
            search(
                config,
                SearchRequest {
                    mode: SearchMode::BestMatch,
                    query: Some("agents".to_string()),
                    ..SearchRequest::default()
                },
            )
        });

        // Assert
        assert!(
            parent.contains("<guidance>Start child agents and coordinate their work.\n- spawn: start a child. `name` is one path segment"),
            "{parent}"
        );
        assert!(
            child.contains(
                "<guidance>Message existing agents in this Session Tree. You cannot start child agents.</guidance>"
            ),
            "{child}"
        );
        assert!(!child.contains("spawn:"), "{child}");
    }

    #[test]
    fn restored_depth_limited_spawning_agent_suppresses_positive_spawn_search_guidance() {
        let mut restored = config();
        restored.settings.tools.subagents = serde_json::from_value(json!({
            "mode": "enabled",
            "operations": ["list_configs", "list", "spawn", "send_message", "interrupt"],
            "concurrent_child_turn_limit": 4,
            "max_depth": 1,
            "current_depth": 1,
        }))
        .expect("restored depth-limited subagents config is valid");

        let result = search(
            &restored,
            SearchRequest {
                mode: SearchMode::BestMatch,
                query: Some("agents".to_string()),
                ..SearchRequest::default()
            },
        );

        assert!(
            result.contains(
                "<guidance>Message existing agents in this Session Tree. You cannot start child agents.\n- interrupt: stop a child's current Turn; the child stays available.\n- list: your children.</guidance>"
            ),
            "{result}"
        );
        assert!(!result.contains("Start child agents"), "{result}");
        assert!(!result.contains("spawn:"), "{result}");
        assert!(!result.contains("Spawn only for new work."), "{result}");
        assert!(!result.contains("list_configs:"), "{result}");
    }

    ///
    /// *Prepare*: An agent with every agent operation, one without `list_configs` (the Vibe CLI's
    /// set), and one with only `list` and `spawn`.
    /// *Do*: Search for "agents" in best_match mode in each.
    /// *Assert*: Each reads its whole text, written out: a line for each operation it has, in
    /// order, once; the last two read nothing of `list_configs`.
    ///
    #[test]
    fn agents_guidance_names_only_the_operations_the_agent_has() {
        // Prepare
        let configs = [
            json!({"mode": "enabled"}),
            json!({"mode": "enabled", "operations": ["list", "spawn", "send_message", "interrupt"]}),
            json!({"mode": "enabled", "operations": ["list", "spawn"]}),
        ]
        .map(|subagents| {
            let mut config = config();
            config.settings.tools.subagents = serde_json::from_value(subagents).unwrap();
            config
        });

        // Do
        let [every, without_list_configs, spawn_and_list] = configs.each_ref().map(|config| {
            search(
                config,
                SearchRequest {
                    mode: SearchMode::BestMatch,
                    query: Some("agents".to_string()),
                    ..SearchRequest::default()
                },
            )
        });

        // Assert
        let full = r#"Start child agents and coordinate their work.
- spawn: start a child. `name` is one path segment, unique for this Session. `message` is its task, sent as its first message: what to do, with what inputs, and what to return. `config_name` starts it from a named configuration of list_configs, with that configuration's instructions; without `config_name`, give `instructions` written for the child's role. spawn returns at once: call `wait` for the result.
- send_message: a follow-up to a child you already started, in this Turn or a later one. The child keeps its context: for more work on the same subject, reuse it with send_message instead of spawning a new child. Spawn only for new work.
- interrupt: stop a child's current Turn; the child stays available.
- list: your children. list_configs: the named configurations."#;
        assert!(
            every.contains(&format!("<guidance>{full}</guidance>")),
            "{every}"
        );
        let without_list_configs_text = r#"Start child agents and coordinate their work.
- spawn: start a child. `name` is one path segment, unique for this Session. `message` is its task, sent as its first message: what to do, with what inputs, and what to return. `config_name` starts it from a named configuration, with that configuration's instructions; without `config_name`, give `instructions` written for the child's role. spawn returns at once: call `wait` for the result.
- send_message: a follow-up to a child you already started, in this Turn or a later one. The child keeps its context: for more work on the same subject, reuse it with send_message instead of spawning a new child. Spawn only for new work.
- interrupt: stop a child's current Turn; the child stays available.
- list: your children."#;
        assert!(
            without_list_configs
                .contains(&format!("<guidance>{without_list_configs_text}</guidance>")),
            "{without_list_configs}"
        );
        let spawn_and_list_text = r#"Start child agents and coordinate their work.
- spawn: start a child. `name` is one path segment, unique for this Session. `message` is its task, sent as its first message: what to do, with what inputs, and what to return. `config_name` starts it from a named configuration, with that configuration's instructions; without `config_name`, give `instructions` written for the child's role. spawn returns at once: call `wait` for the result.
- list: your children."#;
        assert!(
            spawn_and_list.contains(&format!("<guidance>{spawn_and_list_text}</guidance>")),
            "{spawn_and_list}"
        );
        for output in [&without_list_configs, &spawn_and_list] {
            assert!(!output.contains("list_configs"), "{output}");
        }
    }

    #[test]
    fn details_return_exact_filesystem_declarations() {
        let config = config();
        let result = search(
            &config,
            SearchRequest {
                mode: SearchMode::Details,
                functions: vec![
                    "file_system.read_file".to_string(),
                    "file_system.edit".to_string(),
                ],
                ..SearchRequest::default()
            },
        );

        assert_eq!(result.matches("// Result ").count(), 2);
        assert!(result.contains("function read_file"));
        assert!(result.contains("function edit"));
        assert!(!result.contains("function search_replace"));
        assert!(result.contains("offset?: number"));
        assert!(result.contains("old_string: string"));
        assert!(!result.contains("old_str: string"));
        assert!(result.contains("type ReadFileReturned = {"));
        assert!(result.contains("Promise<ReadFileReturned>"));
    }

    ///
    /// *Prepare*: A configuration without the sign-in, one whose capabilities offer it, and one
    /// that also offers the list of the sources the user has not signed in to.
    /// *Do*: Build the top-level tools, direct routes and hook catalog of each.
    /// *Assert*: The second has `request_sign_in`, the third `list_unauthenticated_sources` as
    /// well, routed to the Runtime built-ins `builtin.auth.*`; their names stay reserved in all.
    ///
    #[test]
    fn sign_in_tools_follow_the_capability_set() {
        // Prepare
        let without = config();
        let mut with = config();
        with.capabilities.sign_in = true;
        let mut with_list = with.clone();
        with_list.capabilities.list_unauthenticated_sources = true;
        let mut list_only = config();
        list_only.capabilities.list_unauthenticated_sources = true;

        // Do
        let names = |config: &HarnessConfig| {
            builtin_direct_tools(config)
                .into_iter()
                .map(|tool| tool.name)
                .filter(|name| name.contains("sign_in") || name.contains("unauthenticated"))
                .collect::<Vec<_>>()
        };
        let routes = direct_routes(&with);
        let hooks = hook_tool_catalog(&with);

        // Assert
        assert!(names(&without).is_empty());
        assert_eq!(names(&with), ["request_sign_in"]);
        assert_eq!(
            names(&with_list),
            ["list_unauthenticated_sources", "request_sign_in"]
        );
        assert!(names(&list_only).is_empty());
        assert!(
            hook_tool_catalog(&with_list)
                .iter()
                .any(|key| key.qualified_name == "builtin.auth.list_unauthenticated_sources")
        );
        assert!(
            !hook_tool_catalog(&with)
                .iter()
                .any(|key| key.qualified_name == "builtin.auth.list_unauthenticated_sources")
        );
        assert!(routes.contains(&(
            "request_sign_in".to_string(),
            ToolTarget::RuntimeBuiltin {
                name: RuntimeBuiltinToolName::SignInRequest,
            },
        )));
        assert!(
            hooks
                .iter()
                .any(|key| key.qualified_name == "builtin.auth.request_sign_in")
        );
        assert!(
            !hook_tool_catalog(&without)
                .iter()
                .any(|key| key.qualified_name.starts_with("builtin."))
        );
        for config in [&without, &with, &with_list] {
            assert!(
                reserved_direct_names(
                    &config.settings.tools.command_environment,
                    config.settings.tools.skills,
                )
                .any(|name| name == "request_sign_in")
            );
        }
    }

    ///
    /// *Prepare*: A configuration that offers the sign-in, and one that also offers the list
    /// of the sources the user has not signed in to.
    /// *Do*: Build the top-level tools of each.
    /// *Assert*: `request_sign_in` names `list_unauthenticated_sources` as a place to find ids
    /// only when the model has that tool.
    ///
    #[test]
    fn request_sign_in_names_the_list_only_when_it_is_offered() {
        // Prepare
        let mut with = config();
        with.capabilities.sign_in = true;
        let mut with_list = with.clone();
        with_list.capabilities.list_unauthenticated_sources = true;

        // Do
        let description = |config: &HarnessConfig| {
            builtin_direct_tools(config)
                .into_iter()
                .find(|tool| tool.name == "request_sign_in")
                .expect("request_sign_in is offered")
                .description
        };

        // Assert
        assert!(!description(&with).contains("list_unauthenticated_sources"));
        assert!(description(&with).contains("as a notice gives them"));
        assert!(
            description(&with_list)
                .contains("as list_unauthenticated_sources or a notice gives them")
        );
    }
}
