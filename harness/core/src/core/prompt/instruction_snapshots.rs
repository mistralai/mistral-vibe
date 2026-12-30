//! Exact snapshots of every Harness-authored instruction the model can see.
//!
//! The canonical context snapshot covers one fully enabled request. These
//! snapshots cover what it does not: the system message with each optional
//! section omitted, both compaction requests, and the built-in tool catalog
//! for every command environment. Together they guard that moving instruction
//! text between Rust and data files leaves the model-visible bytes unchanged.

use serde_json::{Value, json};

use crate::core::HarnessConfig;
use crate::core::config::{ImageCostRule, ImageDeliveryMode};
use crate::core::features::background_processes::Mode as BackgroundProcessMode;
use crate::core::features::catalogs::CatalogPlacement;
use crate::core::features::compaction::{
    CompactionBudget, CompactionPhase, CompactionProjection, CompactionProjectionFit,
};
use crate::core::features::model_wait::Mode as ModelWaitMode;
use crate::core::features::skills::{self, SkillDefinition};
use crate::core::features::subagents::Mode as SubagentMode;
use crate::core::prompt::PromptSettings;
use crate::core::prompt::budgeted_system_prompt;
use crate::core::prompt::settings::GuidanceSettings;
use crate::core::testing::config;
use crate::core::tools::command_environment::CommandEnvironment;
use crate::core::tools::resolved::ResolvedTools;
use crate::core::wire::content::ContentBlock;
use crate::core::wire::message::{
    AssistantPart, AssistantSemanticPart, Message, StoredMessage, ToolArguments, ToolOutcome,
};

fn environments() -> [(&'static str, CommandEnvironment); 5] {
    [
        ("disabled", CommandEnvironment::Disabled),
        ("unix", CommandEnvironment::Unix),
        ("git_bash", CommandEnvironment::GitBash),
        ("powershell", CommandEnvironment::PowerShell),
        ("in_memory_bash", CommandEnvironment::in_memory_bash()),
    ]
}

fn all_features(environment: CommandEnvironment) -> HarnessConfig {
    let mut config = config();
    config.system_instructions = String::new();
    config.settings.prompts.guidance = GuidanceSettings::Stock;
    config.settings.tools.background_processes = if environment.is_enabled() {
        BackgroundProcessMode::ENABLED
    } else {
        BackgroundProcessMode::Disabled
    };
    config.settings.tools.command_environment = environment;
    config.settings.tools.subagents = SubagentMode::enabled();
    config.settings.tools.model_wait = ModelWaitMode::Enabled {
        external_input: true,
    };
    config.capabilities.skills = vec![SkillDefinition {
        name: "review".to_string(),
        description: "Review code.".to_string(),
        path: "/skills/review/SKILL.md".to_string(),
    }];
    config
}

fn system_prompt(config: &HarnessConfig) -> String {
    let tools = ResolvedTools::compile(config).expect("snapshot configuration is valid");
    budgeted_system_prompt(config, tools.tool_group_inventory_prompt_section())
}

#[test]
fn system_message_with_each_optional_section() {
    let full = all_features(CommandEnvironment::Unix);
    let mut without_background = full.clone();
    without_background.settings.tools.background_processes = BackgroundProcessMode::Disabled;
    let mut without_subagents = full.clone();
    without_subagents.settings.tools.subagents = SubagentMode::Disabled;
    let mut without_skills = full.clone();
    without_skills.capabilities.skills.clear();
    let mut children_wake_idle_parent = full.clone();
    children_wake_idle_parent.settings.tools.subagents = serde_json::from_value(json!({
        "mode": "enabled",
        "children_wake_idle_parent": true,
    }))
    .expect("agent tools whose children wake the idle parent are valid");
    let mut process_ends_wake_idle_agent = full.clone();
    process_ends_wake_idle_agent
        .settings
        .tools
        .background_processes = serde_json::from_value(json!({
        "mode": "enabled",
        "ends_wake_idle_agent": true,
    }))
    .expect("background processes whose ends wake the idle agent are valid");
    let mut default_guidance = full.clone();
    default_guidance.settings.prompts.guidance = PromptSettings::default().guidance;

    let mut by_profile = serde_json::Map::new();
    for (name, environment) in environments() {
        by_profile.insert(
            name.to_string(),
            reviewable(json!(system_prompt(&all_features(environment)))),
        );
    }

    insta::assert_json_snapshot!(
        "system_message_sections",
        json!({
            "all_features_by_command_environment": by_profile,
            "without_background_processes": reviewable(json!(system_prompt(&without_background))),
            "without_subagents": reviewable(json!(system_prompt(&without_subagents))),
            "without_skills": reviewable(json!(system_prompt(&without_skills))),
            "children_wake_idle_parent": reviewable(json!(system_prompt(&children_wake_idle_parent))),
            "process_ends_wake_idle_agent": reviewable(json!(system_prompt(&process_ends_wake_idle_agent))),
            "default_guidance": reviewable(json!(system_prompt(&default_guidance))),
        })
    );
}

/// The text that names skills of a tool group, which `search_tool_functions`
/// lists with their connector: the skill rules, the `core.skills` note and the
/// `skill` description, with and without catalog skills, and the search
/// results that list them.
#[test]
fn connector_skill_instructions() {
    let connector_config = |catalog: Value, catalogs: CatalogPlacement| {
        let mut value = serde_json::to_value(all_features(CommandEnvironment::Unix)).unwrap();
        value["capabilities"]["tool_groups"] = json!([{
            "name": "mail",
            "description": "Mail tools.",
            "tools": [{
                "name": "search_messages",
                "description": "Search mail messages",
                "input_schema": {"type": "object"},
                "exposure": "programmatic",
            }],
            "skills": [{
                "name": "mail-search",
                "description": "Find mail by sender.",
                "path": "/skills/mail-search/SKILL.md",
            }],
        }]);
        value["capabilities"]["skills"] = catalog;
        let mut config: HarnessConfig =
            serde_json::from_value(value).expect("snapshot configuration is valid");
        config.settings.context.catalogs = catalogs;
        config
    };
    let review_skill = json!({
        "name": "review",
        "description": "Review code.",
        "path": "/skills/review/SKILL.md",
    });
    let mut by_session = serde_json::Map::new();
    for (name, catalog) in [
        ("with_catalog", json!([review_skill])),
        ("without_catalog", json!([])),
    ] {
        let in_system_prompt = connector_config(catalog.clone(), CatalogPlacement::SystemPrompt);
        let as_instructions = connector_config(catalog, CatalogPlacement::Instructions);
        by_session.insert(
            name.to_string(),
            reviewable(json!({
                "system_prompt_rules": skills::rules_prompt_section(&in_system_prompt),
                "system_prompt_skill_description": skills::direct_tool(&in_system_prompt)
                    .expect("the Session offers skill")
                    .description,
                "instructions_rules": skills::rules_prompt_section(&as_instructions),
                "instructions_skills_note": skills::catalog_note(&as_instructions),
                "instructions_skill_description": skills::direct_tool(&as_instructions)
                    .expect("the Session offers skill")
                    .description,
            })),
        );
    }
    let tools =
        ResolvedTools::compile(&connector_config(json!([]), CatalogPlacement::SystemPrompt))
            .expect("snapshot configuration is valid");
    let search = |request: Value, shown: &[&str]| {
        tools
            .search_with_summary(
                serde_json::from_value(request).expect("the search request is valid"),
                &shown.iter().map(ToString::to_string).collect(),
            )
            .content
    };
    let best_match = json!({"mode": "best_match", "query": "search mail", "connectors": ["mail"]});
    insta::assert_json_snapshot!(
        "connector_skill_instructions",
        json!({
            "sessions": by_session,
            "search_results": reviewable(json!({
                "best_match": search(best_match.clone(), &[]),
                "best_match_after_guidance": search(best_match, &["mail"]),
                "all_connector_capabilities": search(
                    json!({"mode": "all_connector_capabilities", "connectors": ["mail"]}),
                    &[],
                ),
            })),
        })
    );
}

#[test]
fn compaction_requests() {
    // The reply ran a tool whose result came back: the in-context request
    // ends with a placeholder for it.
    let history = vec![
        StoredMessage::visible(Message::user_text("Rename the config loader.")),
        StoredMessage::visible(Message::assistant(vec![
            AssistantPart::Content(ContentBlock::text("Renamed it in src/config.rs.")),
            AssistantPart::Semantic(AssistantSemanticPart::ToolCall {
                unknown: Default::default(),
                id: "call-1".to_string(),
                name: "run_tests".to_string(),
                arguments: ToolArguments::Json {
                    unknown: Default::default(),
                    raw: "{}".to_string(),
                    value: json!({}),
                },
                meta: None,
            }),
        ])),
        StoredMessage::visible(Message::tool(
            "call-1".to_string(),
            "run_tests".to_string(),
            ToolOutcome::Success,
            vec![ContentBlock::text("2 passed")],
            None,
        )),
    ];
    let generated = StoredMessage::generated_system(Message::system_text("agent system prompt"));
    let budget = CompactionBudget {
        token_threshold: None,
        image_delivery: ImageDeliveryMode::Native,
        image_cost: ImageCostRule::Fixed { tokens: 8_192 },
    };

    let prompts = PromptSettings::default();
    let mut requests = serde_json::Map::new();
    for (name, extra) in [
        ("without_extra_instructions", ""),
        ("with_extra_instructions", "Keep file paths verbatim."),
    ] {
        let mut canonical = vec![generated.clone()];
        canonical.extend(history.clone());
        let in_context = CompactionProjection::initial(
            &canonical,
            generated.clone(),
            extra,
            &[],
            budget,
            &prompts.compaction,
        );
        let Ok(CompactionProjectionFit::Fitted(projection)) = &in_context else {
            panic!("snapshot compaction request fits without a threshold");
        };
        let messages = projection.messages().to_vec();
        let cut_off_retry = CompactionProjection::restore(
            messages.clone(),
            1,
            CompactionPhase::CutOffRetry {
                unknown: Default::default(),
                attempt: 1,
                partial: None,
            },
            None,
            &[],
            budget,
            &prompts.compaction,
        );
        let standalone = CompactionProjection::restore(
            messages,
            1,
            CompactionPhase::Standalone,
            None,
            &[],
            budget,
            &prompts.compaction,
        );
        requests.insert(
            name.to_string(),
            json!({
                "in_context": model_messages(in_context),
                "standalone": model_messages(standalone),
                "cut_off_retry": model_messages(cut_off_retry),
            }),
        );
    }

    insta::assert_json_snapshot!("compaction_requests", Value::Object(requests));
}

#[test]
fn built_in_tool_catalog_by_command_environment() {
    for (name, environment) in environments() {
        let config = all_features(environment);
        let tools = ResolvedTools::compile(&config).expect("snapshot configuration is valid");
        let snapshot = json!({
            "top_level_tools": tools.top_level_tools(),
            "programmatic_tools": tools.program_descriptors(),
        });
        insta::assert_json_snapshot!(format!("built_in_tools_{name}"), reviewable(snapshot));
    }
}

#[test]
fn model_context_by_discoverable_catalog() {
    let nothing_to_discover = patched(
        config(),
        json!({"settings": {"tools": {
            "file_system": {"mode": "disabled"},
            "command_environment": {"mode": "disabled"},
            "subagents": {"mode": "disabled"},
        }}}),
    );
    let calendar = |exposure: &str| {
        json!({"capabilities": {"tool_groups": [{
            "name": "calendar",
            "tools": [{"name": "list_events", "exposure": exposure}],
        }]}})
    };
    let cases = [
        ("nothing_to_discover", nothing_to_discover.clone()),
        (
            "programmatic_tool",
            patched(nothing_to_discover.clone(), calendar("programmatic")),
        ),
        (
            "direct_tool",
            patched(nothing_to_discover.clone(), calendar("direct")),
        ),
        (
            "described_direct_tool",
            patched(
                nothing_to_discover.clone(),
                json!({"capabilities": {"tool_groups": [{
                    "name": "calendar",
                    "description": "Your work calendar.",
                    "tools": [{"name": "list_events", "exposure": "direct"}],
                }]}}),
            ),
        ),
        (
            "connector_without_tools",
            patched(
                nothing_to_discover.clone(),
                json!({"capabilities": {"tool_groups": [{
                    "name": "drive",
                    "metadata": {"type": "connector", "connector_id": "drive"},
                    "tools": [],
                }]}}),
            ),
        ),
        (
            "subagents",
            patched(
                nothing_to_discover.clone(),
                json!({"settings": {"tools": {"subagents": {"mode": "enabled"}}}}),
            ),
        ),
        (
            "file_system",
            patched(
                config(),
                json!({"settings": {"tools": {"subagents": {"mode": "disabled"}}}}),
            ),
        ),
    ];

    let mut snapshot = serde_json::Map::new();
    for (name, config) in cases {
        let tools = ResolvedTools::compile(&config).expect("snapshot configuration is valid");
        let names = tools
            .top_level_tools()
            .iter()
            .map(|tool| tool.name.clone())
            .collect::<Vec<_>>();
        snapshot.insert(
            name.to_string(),
            json!({
                "top_level_tools": names,
                "system_prompt": reviewable(json!(system_prompt(&config))),
            }),
        );
    }
    insta::assert_json_snapshot!(
        "model_context_by_discoverable_catalog",
        Value::Object(snapshot)
    );
}

fn patched(config: HarnessConfig, patch: Value) -> HarnessConfig {
    fn merge(target: &mut Value, patch: Value) {
        match (target, patch) {
            (Value::Object(target), Value::Object(patch)) => {
                for (key, value) in patch {
                    merge(target.entry(key).or_insert(Value::Null), value);
                }
            }
            (target, patch) => *target = patch,
        }
    }
    let mut value = serde_json::to_value(config).unwrap();
    merge(&mut value, patch);
    serde_json::from_value(value).expect("patched configuration deserializes")
}

fn model_messages(
    projection: Result<CompactionProjectionFit, crate::core::error::CoreError>,
) -> Value {
    let Ok(CompactionProjectionFit::Fitted(projection)) = projection else {
        panic!("snapshot compaction request fits without a threshold");
    };
    reviewable(serde_json::to_value(projection.model_messages()).unwrap())
}

fn reviewable(value: Value) -> Value {
    match value {
        Value::String(text) if text.contains('\n') => json!({
            "$multiline": text.split('\n').collect::<Vec<_>>()
        }),
        Value::Array(values) => Value::Array(values.into_iter().map(reviewable).collect()),
        Value::Object(fields) => Value::Object(
            fields
                .into_iter()
                .map(|(key, value)| (key, reviewable(value)))
                .collect(),
        ),
        value => value,
    }
}
