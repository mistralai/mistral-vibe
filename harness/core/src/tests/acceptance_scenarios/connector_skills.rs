//! Skills of tool groups: `search_tool_functions` lists them in their
//! connector's entry, and the skill catalog leaves them out.

use super::instructions_support::note;
use super::*;
use crate::core::testing::CatalogPlacement;

const CATALOG_NAME_RULE: &str = "Call `skill` only with a name listed under `## Skill catalog`. Connector names and unlisted names in skill instructions are not skills.";

/// The rules that replace [`CATALOG_NAME_RULE`] while `search_tool_functions`
/// lists skills and the catalog lists others.
const CONNECTOR_SKILL_RULES: &str = "Connectors can also ship skills. They are not under `## Skill catalog`: a `search_tool_functions` result lists them in the connector's `<skills>` block. Treat them like listed skills: when a request matches a connector skill description, call `skill` with its exact name before you call that connector's tools.\n\nCall `skill` only with a name listed under `## Skill catalog` or in a connector's `<skills>` block returned by `search_tool_functions`. Connector names and unlisted names in skill instructions are not skills.";

/// [`CONNECTOR_SKILL_RULES`] while the catalog lists no skill.
const CONNECTOR_SKILL_RULES_WITHOUT_CATALOG: &str = "Connectors can also ship skills. A `search_tool_functions` result lists them in the connector's `<skills>` block. Treat them like listed skills: when a request matches a connector skill description, call `skill` with its exact name before you call that connector's tools.\n\nCall `skill` only with a name listed in a connector's `<skills>` block returned by `search_tool_functions`. Connector names and unlisted names in skill instructions are not skills.";

/// The connector paragraphs of [`CONNECTOR_SKILL_RULES`] and
/// [`CONNECTOR_SKILL_RULES_WITHOUT_CATALOG`].
const CONNECTOR_PARAGRAPH: &str = "Connectors can also ship skills. They are not under `## Skill catalog`: a `search_tool_functions` result lists them in the connector's `<skills>` block. Treat them like listed skills: when a request matches a connector skill description, call `skill` with its exact name before you call that connector's tools.";
const CONNECTOR_PARAGRAPH_WITHOUT_CATALOG: &str = "Connectors can also ship skills. A `search_tool_functions` result lists them in the connector's `<skills>` block. Treat them like listed skills: when a request matches a connector skill description, call `skill` with its exact name before you call that connector's tools.";

/// The name rule of [`CONNECTOR_SKILL_RULES_WITHOUT_CATALOG`].
const CONNECTOR_SKILL_NAMES_WITHOUT_CATALOG: &str = "Call `skill` only with a name listed in a connector's `<skills>` block returned by `search_tool_functions`. Connector names and unlisted names in skill instructions are not skills.";

/// The name rule of the `core.skills` note with a catalog skill, which adds to
/// the system prompt's catalog-name rule.
const NOTE_NAME_RULE: &str = "You can also call `skill` with a name listed in a connector's `<skills>` block returned by `search_tool_functions`.";

const SKILL_DESCRIPTION: &str = "Load a specialized skill that provides domain-specific instructions and workflows. When a task matches one of the available skills listed in your system prompt, call this tool with the exact skill name to load the full skill instructions. Only listed names are valid. Call exactly with {\"name\":\"<exact name>\"}; no other argument keys are accepted.";

/// [`SKILL_DESCRIPTION`] while `search_tool_functions` lists skills and the
/// catalogs are in the system prompt.
const CONNECTOR_SKILL_DESCRIPTION: &str = "Load a specialized skill that provides domain-specific instructions and workflows. When a task matches one of the available skills listed in your system prompt or in a connector's `<skills>` block of a `search_tool_functions` result, call this tool with the exact skill name to load the full skill instructions. Only listed names are valid. Call exactly with {\"name\":\"<exact name>\"}; no other argument keys are accepted.";

/// A `best_match` search of `mail` in a Session with [`connector_skills`].
const MAIL_SEARCH_RESULT: &str = "---\nmode: best_match\nrelevantFunctionCount: 2\nrelatedFunctionCount: 2\nrelatedConnectorCount: 1\nrelevantConnectorNoticeCount: 1\n---\n\n# Best Matching Tool Candidates\n\n1. mail.search_messages - 6.2\n2. mail.read_message - 0.7\n\n# Connector Guidance\n\nSome connectors below ship skills, listed in their `<skills>` block. Before you call such a connector's tools, load each of its skills that matches the request with `skill`.\n\n<connector-guidance>\n  <connector>\n    <name>mail</name>\n    <status>connected</status>\n    <guidance>Mail tools.</guidance>\n    <skills>\n      <skill>\n        <name>mail-search</name>\n        <description>Find, read & compare mail messages.</description>\n      </skill>\n      <skill>\n        <name>mail-draft</name>\n        <description>Draft replies.</description>\n      </skill>\n    </skills>\n  </connector>\n</connector-guidance>";

const REVIEW_CATALOG: &str = "## Skill catalog\n\n- review: Review code.";

/// A `mail` connector with guidance and a `docs` connector without it, each
/// with programmatic tools.
fn tool_groups() -> Value {
    json!([
        {
            "name": "mail",
            "description": "Mail tools.",
            "tools": [
                {
                    "name": "search_messages",
                    "description": "Search mail messages",
                    "input_schema": {"type": "object"},
                    "exposure": "programmatic",
                },
                {
                    "name": "read_message",
                    "description": "Read one mail message",
                    "input_schema": {"type": "object"},
                    "exposure": "programmatic",
                },
            ],
        },
        {
            "name": "docs",
            "tools": [{
                "name": "create_document",
                "description": "Create a document",
                "input_schema": {"type": "object"},
                "exposure": "programmatic",
            }],
        },
    ])
}

fn review_skill() -> Value {
    json!({
        "name": "review",
        "description": "Review code.",
        "path": "/skills/review/SKILL.md",
    })
}

/// Two `mail` skills and one `docs` skill, each with the name of its tool
/// group. Each connector lists its own skills in its group's order.
fn connector_skills() -> [(&'static str, Value); 3] {
    [
        (
            "mail",
            json!({
                "name": "mail-search",
                "description": "Find, read & compare mail messages.",
                "path": "/skills/mail-search/SKILL.md",
            }),
        ),
        (
            "docs",
            json!({
                "name": "docs-style",
                "description": "Write documents in the house style.",
                "path": "/skills/docs-style/SKILL.md",
            }),
        ),
        (
            "mail",
            json!({
                "name": "mail-draft",
                "description": "Draft replies.",
                "path": "/skills/mail-draft/SKILL.md",
            }),
        ),
    ]
}

/// Adds each of `skills` to the `skills` of its group in `groups`.
fn add_group_skills(groups: &mut Value, skills: &[(&str, Value)]) {
    for (name, skill) in skills {
        let group = groups
            .as_array_mut()
            .expect("tool groups are an array")
            .iter_mut()
            .find(|group| group["name"] == *name)
            .expect("the skill's tool group exists");
        if group.get("skills").is_none() {
            group["skills"] = json!([]);
        }
        group["skills"].as_array_mut().unwrap().push(skill.clone());
    }
}

/// The test configuration with [`tool_groups`], the catalog skills `catalog`
/// and the tool group skills `group_skills`, as a Runtime sends it.
fn config_value(catalog: &[Value], group_skills: &[(&str, Value)]) -> Value {
    let mut value = serde_json::to_value(config()).unwrap();
    value["capabilities"]["tool_groups"] = tool_groups();
    add_group_skills(&mut value["capabilities"]["tool_groups"], group_skills);
    value["capabilities"]["skills"] = json!(catalog);
    value
}

fn config_with(catalog: &[Value], group_skills: &[(&str, Value)]) -> HarnessConfig {
    serde_json::from_value(config_value(catalog, group_skills)).expect("the configuration is valid")
}

fn system_prompt(completion: &Value) -> &str {
    completion["model_input"]["messages"]["messages"][0]["content"][0]["text"]
        .as_str()
        .expect("the first model message is the generated system prompt")
}

fn skill_description(completion: &Value) -> &str {
    completion["model_input"]["tool_catalog"]["tools"]
        .as_array()
        .expect("the completion replaces the tool catalog")
        .iter()
        .find(|tool| tool["name"] == "skill")
        .expect("the Session offers `skill`")["description"]
        .as_str()
        .expect("a tool has a description")
}

fn tool_names(completion: &Value) -> Vec<&str> {
    completion["model_input"]["tool_catalog"]["tools"]
        .as_array()
        .expect("the completion replaces the tool catalog")
        .iter()
        .map(|tool| tool["name"].as_str().expect("a tool has a name"))
        .collect()
}

/// The model calls `search_tool_functions` once; Core answers it itself and
/// asks for the next completion. Returns that completion Action.
#[allow(clippy::too_many_arguments)]
fn discover(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    completion: &Value,
    call_id: &str,
    arguments: Value,
    iteration: u64,
    summary: Value,
    result_text: &str,
) -> Value {
    let calls = vec![tool_call(call_id, "search_tool_functions", arguments)];
    let next = runtime
        .apply(
            tool_call_completion(action_id(completion), calls.clone()),
            running(turn_id)
                .dispatch(llm_call(iteration))
                .observe(assistant_tool_calls_committed(turn_id, completion, &calls))
                .observe(core_tool_execution_started(turn_id, call_id))
                .observe(json!({
                    "type": "tool_discovery_finished",
                    "turn_id": turn_id,
                    "call_id": call_id,
                    "summary": summary,
                }))
                .observe(tool_execution_finished(
                    turn_id,
                    call_id,
                    json!({
                        "type": "success",
                        "content": [{"type": "text", "text": result_text}],
                    }),
                )),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            model_tool_text(call_id, "search_tool_functions", result_text),
        ],
    );
    next
}

fn summary(kind: &str, tool_count: usize, group_namespaces: &[&str]) -> Value {
    json!({
        "kind": kind,
        "tool_count": tool_count,
        "connector_notice_count": 0,
        "group_namespaces": group_namespaces,
    })
}

/// *Prepare*: One Session with a catalog skill and skills of the `mail` and
/// `docs` tool groups, and one with the catalog skill only.
/// *Do*: Start a Turn in each. In the first, search the `mail` connector, load
/// `mail-search` with `skill`, and answer.
/// *Assert*: The configuration serializes the skills of `mail` as sent. Both system
/// prompts list only `review`; the first one replaces the catalog-name rule
/// with the connector-skill rules and is otherwise identical, and its `skill`
/// description also names `<skills>` blocks. The search lists both `mail`
/// skills in the group's order after the connector's guidance, with the line about
/// skills before `<connector-guidance>`. `skill` loads the connector skill
/// through `skill.read`.
#[test]
fn connector_skills_reach_the_model_through_tool_discovery() {
    // Prepare
    let turn_id = "connector-skills";
    let sent = config_value(&[review_skill()], &connector_skills());
    let configuration: HarnessConfig = serde_json::from_value(sent.clone()).unwrap();
    let mut runtime = SynchronousRuntime::new(configuration.clone());
    let mut catalog_only = SynchronousRuntime::new(config_with(&[review_skill()], &[]));

    // Do
    let first = runtime.start_turn(turn_id, "find the latest mail");
    let catalog_only_first = catalog_only.start_turn(turn_id, "find the latest mail");

    // Assert
    assert_eq!(
        serde_json::to_value(&configuration).unwrap()["capabilities"]["tool_groups"][0]["skills"],
        sent["capabilities"]["tool_groups"][0]["skills"]
    );
    let catalog_only_prompt = system_prompt(&catalog_only_first);
    assert_eq!(catalog_only_prompt.matches(CATALOG_NAME_RULE).count(), 1);
    // The catalog lists the `review` skill alone, before the connector groups.
    assert!(catalog_only_prompt.contains(&format!(
        "{REVIEW_CATALOG}\n\n## Searchable connector groups"
    )));
    assert_eq!(
        system_prompt(&first),
        catalog_only_prompt.replace(CATALOG_NAME_RULE, CONNECTOR_SKILL_RULES)
    );
    assert_eq!(skill_description(&catalog_only_first), SKILL_DESCRIPTION);
    assert_eq!(skill_description(&first), CONNECTOR_SKILL_DESCRIPTION);
    assert_eq!(tool_names(&first), tool_names(&catalog_only_first));

    // Do
    let after_search = discover(
        &mut runtime,
        turn_id,
        &first,
        "search-mail",
        json!({"mode": "best_match", "query": "search mail messages", "connectors": ["mail"]}),
        1,
        summary("best_match", 2, &["mail"]),
        MAIL_SEARCH_RESULT,
    );
    let skill_calls = vec![tool_call(
        "load-mail-search",
        "skill",
        json!({"name": "mail-search"}),
    )];
    let skill_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &after_search,
            &skill_calls,
            [runtime_tool("skill.read", json!({"name": "mail-search"}))],
        )
        .only_action();
    let skill_text = "Skill path: /skills/mail-search/SKILL.md\n\nSearch by sender first.";
    let skill_result = json!({
        "type": "tool_succeeded",
        "action_id": skill_action["action_id"],
        "call_id": skill_action["call_id"],
        "result": {
            "type": "success",
            "content": [{"type": "text", "text": skill_text}],
            "structured_content": skill_text,
        },
    });
    let after_skill = runtime
        .apply(
            skill_result.clone(),
            running(turn_id)
                .dispatch(llm_call(2))
                .observe_completed_tool_result(&skill_action, &skill_result, 1),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &after_skill,
        "append",
        &[
            model_assistant_tool_calls(&skill_calls),
            model_tool_text("load-mail-search", "skill", skill_text),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &after_skill, "Here is the latest mail.");
}

/// *Prepare*: Skills of the `mail` and `docs` tool groups and no catalog
/// skill, once with the catalogs in the system prompt and once as
/// instructions.
/// *Do*: Start a Turn in each.
/// *Assert*: Neither request has a `## Skill catalog` section, and both offer
/// `skill`. In both placements, the name rule and the `skill` description name
/// only `<skills>` blocks, and nothing names a `## Skill catalog`. In the
/// system prompt, the rules also hold the connector paragraph; as
/// instructions, the `core.skills` note holds it alone.
#[test]
fn connector_skills_alone_offer_skill_without_a_catalog() {
    // Prepare
    let skills = connector_skills();
    let mut in_system_prompt = SynchronousRuntime::new(config_with(&[], &skills));
    let mut instructions_config = config_with(&[], &skills);
    instructions_config.settings.context.catalogs = CatalogPlacement::Instructions;
    let mut as_instructions = SynchronousRuntime::new(instructions_config);

    // Do
    let system_prompt_first = in_system_prompt.start_turn("system-prompt", "hello");
    let instructions_first =
        super::instructions_support::start(&mut as_instructions, "instructions", "hello");

    // Assert
    let connectors = "## Searchable connector groups\n\n- file_system\n- self\n- mail\n- docs\n\nHere are tools that are NOT available in `run_typescript` and `search_tool_functions`, call them directly: `skill`";
    let prompt = system_prompt(&system_prompt_first);
    assert!(prompt.ends_with(connectors));
    as_instructions.assert_last_model_message_update(
        &instructions_first,
        "replace",
        &[
            model_system(),
            note("core.skills", CONNECTOR_PARAGRAPH_WITHOUT_CATALOG),
            note("core.connectors", connectors),
            model_user_text("hello"),
        ],
    );
    for (completion, request) in [
        (&system_prompt_first, in_system_prompt.last_model_request()),
        (&instructions_first, as_instructions.last_model_request()),
    ] {
        let (messages, _) = request;
        let text = serde_json::to_string(messages).unwrap();
        // The heading on its own line: the skill rules name the section in backticks.
        assert!(!text.contains("\\n## Skill catalog\\n"));
        assert!(tool_names(completion).contains(&"skill"));
    }
    assert!(prompt.contains(CONNECTOR_SKILL_RULES_WITHOUT_CATALOG));
    let instructions_prompt = system_prompt(&instructions_first);
    assert!(instructions_prompt.contains(CONNECTOR_SKILL_NAMES_WITHOUT_CATALOG));
    assert!(!instructions_prompt.contains("Connectors can also ship skills"));
    for completion in [&system_prompt_first, &instructions_first] {
        assert!(!system_prompt(completion).contains(CATALOG_NAME_RULE));
        assert!(!system_prompt(completion).contains("You can also call `skill`"));
        assert!(skill_description(completion).contains(
            "listed in a connector's `<skills>` block of a `search_tool_functions` result,"
        ));
        assert!(!skill_description(completion).contains("Skill catalog"));
    }
}

/// *Prepare*: The same Sessions with and without skills of the `docs` tool
/// group, whose connector has no description and no notice.
/// *Do*: Search `docs` in `best_match` and `all_connector_capabilities` mode
/// in each Session.
/// *Assert*: With skills, each result has a `docs` entry that lists only its
/// skill, after the line about skills. Without skills, the results have no
/// connector guidance, as before.
#[test]
fn a_connector_with_skills_and_no_guidance_gets_an_entry() {
    // Prepare
    let turn_id = "docs-skills";
    let mut runtime = SynchronousRuntime::new(config_with(&[review_skill()], &connector_skills()));
    let mut catalog_only = SynchronousRuntime::new(config_with(&[review_skill()], &[]));
    let docs_entry = "# Connector Guidance\n\nSome connectors below ship skills, listed in their `<skills>` block. Before you call such a connector's tools, load each of its skills that matches the request with `skill`.\n\n<connector-guidance>\n  <connector>\n    <name>docs</name>\n    <status>connected</status>\n    <skills>\n      <skill>\n        <name>docs-style</name>\n        <description>Write documents in the house style.</description>\n      </skill>\n    </skills>\n  </connector>\n</connector-guidance>";
    let best_match =
        json!({"mode": "best_match", "query": "create document", "connectors": ["docs"]});
    let best_match_head = |notice_count: usize| {
        format!(
            "---\nmode: best_match\nrelevantFunctionCount: 1\nrelatedFunctionCount: 1\nrelatedConnectorCount: 1\nrelevantConnectorNoticeCount: {notice_count}\n---\n\n# Best Matching Tool Candidates\n\n1. docs.create_document - 2.3"
        )
    };
    let all = json!({"mode": "all_connector_capabilities", "connectors": ["docs"]});
    let all_head = |notice_count: usize| {
        format!(
            "---\nmode: all_connector_capabilities\nrelevantFunctionCount: 1\nrelatedFunctionCount: 1\nrelatedConnectorCount: 1\nrelevantConnectorNoticeCount: {notice_count}\n---\n\n# All Connector Capabilities\n\n1. docs.create_document"
        )
    };

    // Do
    let first = runtime.start_turn(turn_id, "write a document");
    let after_best_match = discover(
        &mut runtime,
        turn_id,
        &first,
        "best-match-docs",
        best_match.clone(),
        1,
        summary("best_match", 1, &["docs"]),
        &format!("{}\n\n{docs_entry}", best_match_head(1)),
    );
    let after_all = discover(
        &mut runtime,
        turn_id,
        &after_best_match,
        "all-docs",
        all.clone(),
        2,
        summary("all_connector_capabilities", 1, &["docs"]),
        &format!("{}\n\n{docs_entry}", all_head(1)),
    );
    runtime.finish_turn_with_text(turn_id, &after_all, "done");
    let catalog_only_first = catalog_only.start_turn(turn_id, "write a document");
    let catalog_only_after_best_match = discover(
        &mut catalog_only,
        turn_id,
        &catalog_only_first,
        "best-match-docs",
        best_match,
        1,
        summary("best_match", 1, &["docs"]),
        &best_match_head(0),
    );
    let catalog_only_after_all = discover(
        &mut catalog_only,
        turn_id,
        &catalog_only_after_best_match,
        "all-docs",
        all,
        2,
        summary("all_connector_capabilities", 1, &["docs"]),
        &all_head(0),
    );
    catalog_only.finish_turn_with_text(turn_id, &catalog_only_after_all, "done");
}

/// *Prepare*: The same Sessions with and without skills of the `mail` tool
/// group.
/// *Do*: Load the details of `mail.search_messages` in each Session.
/// *Assert*: Both results are the same declaration, with no connector
/// guidance and no skills.
#[test]
fn details_results_do_not_list_connector_skills() {
    // Prepare
    let turn_id = "mail-details";
    let details = "---\nmode: details\nrelevantFunctionCount: 1\nrelatedFunctionCount: 1\nrelatedConnectorCount: 1\nrelevantConnectorNoticeCount: 0\nrequestedFunctionCount: 1\nloadedFunctionCount: 1\nloadedFunctions:\n  - name: mail.search_messages\n    connector: mail\n---\n\n# Tool Function Details\n\n```ts\n// Result 1.\n// connector: mail\n// function: mail.search_messages\n// tool: tools.mail.search_messages\n\ndeclare namespace tools.mail {\n  type SearchMessagesArg = Record<string, unknown>;\n  type SearchMessagesReturned = unknown;\n  /**\n   * Search mail messages\n   */\n  function search_messages(arg?: SearchMessagesArg): Promise<SearchMessagesReturned>;\n}\n```";

    for group_skills in [connector_skills().to_vec(), Vec::new()] {
        let mut runtime = SynchronousRuntime::new(config_with(&[review_skill()], &group_skills));
        let first = runtime.start_turn(turn_id, "how do I search mail?");

        // Do
        let after_details = discover(
            &mut runtime,
            turn_id,
            &first,
            "mail-details",
            json!({"mode": "details", "functions": ["mail.search_messages"]}),
            1,
            summary("details", 1, &["mail"]),
            details,
        );

        // Assert
        runtime.finish_turn_with_text(turn_id, &after_details, "Use search_messages.");
    }
}

/// *Prepare*: A catalog skill and a skill of a `chat` tool group whose only
/// tool is a direct tool; and the same Session with the catalog skill alone.
/// *Do*: Start a Turn in each.
/// *Assert*: Both requests are the same: `search_tool_functions` does not list
/// the `chat` skill, so no text names connector skills, and the catalog lists
/// `review` alone.
#[test]
fn skills_of_groups_that_search_does_not_list_add_no_text() {
    // Prepare
    let mut groups = tool_groups();
    groups.as_array_mut().unwrap().push(json!({
        "name": "chat",
        "description": "Chat tools.",
        "tools": [{
            "name": "send_message",
            "description": "Send a chat message",
            "input_schema": {"type": "object"},
            "exposure": "direct",
        }],
    }));
    let config = |group_skills: &[(&str, Value)]| -> HarnessConfig {
        let mut value = config_value(&[review_skill()], &[]);
        value["capabilities"]["tool_groups"] = groups.clone();
        add_group_skills(&mut value["capabilities"]["tool_groups"], group_skills);
        serde_json::from_value(value).expect("the configuration is valid")
    };
    let hidden = [(
        "chat",
        json!({
            "name": "chat-tone",
            "description": "Write chat messages in the team's tone.",
            "path": "/skills/chat-tone/SKILL.md",
        }),
    )];
    let mut with_hidden = SynchronousRuntime::new(config(&hidden));
    let mut catalog_only = SynchronousRuntime::new(config(&[]));

    // Do
    let first = with_hidden.start_turn("hidden", "hello");
    let catalog_only_first = catalog_only.start_turn("hidden", "hello");

    // Assert
    assert_eq!(first["model_input"], catalog_only_first["model_input"]);
    assert!(system_prompt(&first).contains(CATALOG_NAME_RULE));
    assert!(system_prompt(&first).contains(REVIEW_CATALOG));
}

/// *Prepare*: Catalogs as instructions, in a Session with a catalog skill and
/// skills of the `mail` and `docs` tool groups, and in one with the catalog
/// skill alone.
/// *Do*: Start a Turn in each.
/// *Assert*: The system prompts and the `skill` descriptions are the same, so
/// the users share a prompt cache; the first Session's `core.skills` note holds
/// the catalog, the connector paragraph and a name rule that adds to the system
/// prompt's.
#[test]
fn with_catalogs_as_instructions_connector_skills_change_only_the_skills_note() {
    // Prepare
    let as_instructions = |group_skills: &[(&str, Value)]| {
        let mut config = config_with(&[review_skill()], group_skills);
        config.settings.context.catalogs = CatalogPlacement::Instructions;
        SynchronousRuntime::new(config)
    };
    let mut with_connector_skills_runtime = as_instructions(&connector_skills());
    let mut catalog_only = as_instructions(&[]);

    // Do
    let first = super::instructions_support::start(
        &mut with_connector_skills_runtime,
        "instructions",
        "hello",
    );
    let catalog_only_first =
        super::instructions_support::start(&mut catalog_only, "instructions", "hello");

    // Assert
    assert_eq!(system_prompt(&first), system_prompt(&catalog_only_first));
    assert_eq!(
        first["model_input"]["tool_catalog"],
        catalog_only_first["model_input"]["tool_catalog"]
    );
    let connectors = "## Searchable connector groups\n\n- file_system\n- self\n- mail\n- docs\n\nHere are tools that are NOT available in `run_typescript` and `search_tool_functions`, call them directly: `skill`";
    with_connector_skills_runtime.assert_last_model_message_update(
        &first,
        "replace",
        &[
            model_system(),
            note(
                "core.skills",
                &format!("{REVIEW_CATALOG}\n\n{CONNECTOR_PARAGRAPH}\n\n{NOTE_NAME_RULE}"),
            ),
            note("core.connectors", connectors),
            model_user_text("hello"),
        ],
    );
}

/// A `drive` connector that needs sign-in: a notice with no tools.
fn drive_needing_sign_in() -> Value {
    json!({
        "name": "drive",
        "description": "Drive files.",
        "metadata": {"type": "connector", "connector_id": "drive"},
        "tools": [],
    })
}

/// `drive` once the user signed in: a connected connector with a tool.
fn drive_connected() -> Value {
    json!({
        "name": "drive",
        "description": "Drive files.",
        "tools": [{
            "name": "search_files",
            "description": "Search Drive files",
            "input_schema": {"type": "object"},
            "exposure": "programmatic",
        }],
    })
}

fn drive_skill() -> (&'static str, Value) {
    (
        "drive",
        json!({
            "name": "drive-search",
            "description": "Find files by owner or folder.",
            "path": "/skills/drive-search/SKILL.md",
        }),
    )
}

/// A Session with [`tool_groups`] plus `groups`, session tools on, the
/// catalogs placed by `catalogs`, the catalog skills `catalog` and the tool
/// group skills `group_skills`.
fn session_with(
    groups: &[Value],
    catalog: &[Value],
    group_skills: &[(&str, Value)],
    catalogs: CatalogPlacement,
) -> HarnessConfig {
    let mut value = config_value(catalog, &[]);
    value["capabilities"]["tool_groups"]
        .as_array_mut()
        .unwrap()
        .extend(groups.iter().cloned());
    add_group_skills(&mut value["capabilities"]["tool_groups"], group_skills);
    value["settings"]["tools"]["sessions"] = json!({"mode": "enabled"});
    let mut config: HarnessConfig =
        serde_json::from_value(value).expect("the configuration is valid");
    config.settings.context.catalogs = catalogs;
    config
}

/// *Prepare*: In each catalog placement, a Session whose only skills are of
/// tool groups that `search_tool_functions` does not list: a connector that
/// needs sign-in and a group with only direct tools; and the same Session with
/// no skill.
/// *Do*: Start a Turn in each.
/// *Assert*: With catalogs in the system prompt, the requests are the same: no
/// `skill` tool, no skill rules and no skill guidance, as for a Session with
/// no skill. With catalogs as instructions, the Session offers `skill` with the
/// rule that names `<skills>` blocks, and has no `core.skills` note, so a later
/// sign-in adds only that note. A Session whose only skills are of a group with
/// only direct tools and no description, and no other tool that discovery
/// finds, has no `search_tool_functions`, so in either placement it gets the request of a
/// Session with no skill.
#[test]
fn skills_that_no_list_shows_add_skill_only_with_catalogs_as_instructions() {
    // Prepare
    let chat = json!({
        "name": "chat",
        "description": "Chat tools.",
        "tools": [{
            "name": "send_message",
            "description": "Send a chat message",
            "input_schema": {"type": "object"},
            "exposure": "direct",
        }],
    });
    let hidden = ["drive", "chat"].map(|group| {
        (
            group,
            json!({
                "name": format!("{group}-skill"),
                "description": "A skill of a group that search does not list.",
                "path": format!("/skills/{group}-skill/SKILL.md"),
            }),
        )
    });
    let groups = [drive_needing_sign_in(), chat];

    for catalogs in [
        CatalogPlacement::SystemPrompt,
        CatalogPlacement::Instructions,
    ] {
        let mut with_hidden =
            SynchronousRuntime::new(session_with(&groups, &[], &hidden, catalogs));
        let mut without_skills = SynchronousRuntime::new(session_with(&groups, &[], &[], catalogs));

        // Do
        let first = super::instructions_support::start(&mut with_hidden, "hidden", "hello");
        let without_first =
            super::instructions_support::start(&mut without_skills, "hidden", "hello");

        // Assert
        match catalogs {
            CatalogPlacement::SystemPrompt => {
                assert_eq!(first["model_input"], without_first["model_input"]);
                assert!(!tool_names(&first).contains(&"skill"));
                assert_eq!(
                    with_hidden.last_model_request(),
                    without_skills.last_model_request()
                );
            }
            CatalogPlacement::Instructions => {
                assert!(tool_names(&first).contains(&"skill"));
                let prompt = system_prompt(&first);
                assert!(prompt.contains(CONNECTOR_SKILL_NAMES_WITHOUT_CATALOG));
                assert!(!prompt.contains("Connectors can also ship skills"));
                let (messages, _) = with_hidden.last_model_request();
                assert!(
                    !serde_json::to_string(messages)
                        .unwrap()
                        .contains("core.skills")
                );
            }
        }

        // Prepare: the `chat` group alone, without a description, and no
        // built-in group that programs reach, so the Session offers no
        // discovery.
        let direct_only = |group_skills: &[(&str, Value)]| {
            let mut value = serde_json::to_value(config()).unwrap();
            let mut chat = groups[1].clone();
            chat["description"] = json!("");
            value["capabilities"]["tool_groups"] = json!([chat]);
            value["settings"]["tools"]["file_system"] = json!({"mode": "disabled"});
            value["settings"]["tools"]["command_environment"] = json!({"mode": "disabled"});
            for feature in ["subagents", "background_processes", "sessions"] {
                value["settings"]["tools"][feature] = json!({"mode": "disabled"});
            }
            add_group_skills(&mut value["capabilities"]["tool_groups"], group_skills);
            let mut config: HarnessConfig =
                serde_json::from_value(value).expect("the configuration is valid");
            config.settings.context.catalogs = catalogs;
            SynchronousRuntime::new(config)
        };
        let mut with_chat_skill = direct_only(&hidden[1..]);
        let mut without_chat_skill = direct_only(&[]);

        // Do
        let first = super::instructions_support::start(&mut with_chat_skill, "direct", "hello");
        let without_first =
            super::instructions_support::start(&mut without_chat_skill, "direct", "hello");

        // Assert
        assert!(!tool_names(&first).contains(&"search_tool_functions"));
        assert_eq!(
            first["model_input"], without_first["model_input"],
            "{catalogs:?}"
        );
    }
}

/// *Prepare*: A Session with a skill of `drive`, which needs sign-in, after one
/// finished Turn: with a catalog skill and catalogs in the system prompt, with
/// a catalog skill and catalogs as instructions, and with no catalog skill and
/// catalogs as instructions.
/// *Do*: Reconfigure the capabilities as if the user signed in to `drive`, then
/// start a Turn.
/// *Assert*: Before sign-in, no text names connector skills except the name
/// rule of the Session without a catalog skill. After it, with catalogs in the
/// system prompt, the system prompt has the connector-skill rules and `skill`
/// names `<skills>` blocks; with catalogs as instructions, the system prompt
/// and the tools do not change, so the history keeps its prompt cache, and a
/// newer `core.skills` note before the new user message names connector skills.
#[test]
fn a_connectors_skills_reach_the_model_once_it_is_connected() {
    let review = [review_skill()];
    for (catalogs, catalog) in [
        (CatalogPlacement::SystemPrompt, &review[..]),
        (CatalogPlacement::Instructions, &review[..]),
        (CatalogPlacement::Instructions, &[][..]),
    ] {
        // Prepare
        let skills = [drive_skill()];
        let mut runtime = SynchronousRuntime::new(session_with(
            &[drive_needing_sign_in()],
            catalog,
            &skills,
            catalogs,
        ));
        let first = super::instructions_support::start(&mut runtime, "first", "hello");
        let (before, before_tools) = runtime.last_model_request();
        let (before, before_tools) = (before.to_vec(), before_tools.to_vec());
        runtime.finish_turn_with_text("first", &first, "hi");
        let connected = session_with(&[drive_connected()], catalog, &skills, catalogs);

        // Do
        runtime.apply(
            json!({"type": "reconfigure", "changes": [
                {"type": "capabilities", "value": connected.capabilities},
            ]}),
            completed("first", vec![json!({"type": "text", "text": "hi"})]),
        );
        let second =
            super::instructions_support::start(&mut runtime, "second", "find my drive files");

        // Assert
        let label = format!("{catalogs:?}, {} catalog skills", catalog.len());
        assert!(
            !system_prompt(&first).contains("Connectors can also ship skills"),
            "{label}"
        );
        let (after, after_tools) = runtime.last_model_request();
        let messages = serde_json::to_string(after).unwrap();
        match catalogs {
            CatalogPlacement::SystemPrompt => {
                assert!(!skill_description(&first).contains("<skills>"));
                assert!(system_prompt(&second).contains(CONNECTOR_SKILL_RULES));
                assert_eq!(skill_description(&second), CONNECTOR_SKILL_DESCRIPTION);
                assert!(!messages.contains("core.skills"));
            }
            CatalogPlacement::Instructions => {
                assert_eq!(after[0], before[0], "{label}");
                assert_eq!(after_tools, before_tools.as_slice(), "{label}");
                let skills_note = after
                    .iter()
                    .rposition(|message| message.to_string().contains("core.skills"))
                    .expect("a newer core.skills note");
                assert_eq!(skills_note, after.len() - 2, "{label}");
                let note = after[skills_note].to_string();
                if catalog.is_empty() {
                    assert!(
                        note.contains("Connectors can also ship skills. A "),
                        "{label}"
                    );
                } else {
                    assert!(note.contains("You can also call `skill`"), "{label}");
                }
            }
        }
        assert!(messages.contains("find my drive files"));
    }
}

/// *Prepare*: A Session that overrides the search note and the connector
/// paragraph in `settings.prompts.skills`, and settings with an unknown key
/// there.
/// *Do*: Start a Turn and search `mail`; read the other settings.
/// *Assert*: The system prompt and the search result use the overrides, and
/// the other text keeps its default; the unknown key is refused.
#[test]
fn settings_prompts_skills_change_the_connector_skill_text() {
    // Prepare
    let turn_id = "overrides";
    let mut value = config_value(&[review_skill()], &connector_skills());
    value["settings"]["prompts"]["skills"] =
        json!({"search_note": "OVERRIDDEN NOTE", "connector_skills": "OVERRIDDEN PARAGRAPH"});
    let configuration: HarnessConfig =
        serde_json::from_value(value.clone()).expect("a partial override is valid");
    let mut runtime = SynchronousRuntime::new(configuration);
    value["settings"]["prompts"]["skills"] = json!({"unknown": "text"});

    // Do
    let first = runtime.start_turn(turn_id, "find the latest mail");
    let unknown = serde_json::from_value::<HarnessConfig>(value);

    // Assert
    let prompt = system_prompt(&first);
    assert!(prompt.contains("OVERRIDDEN PARAGRAPH\n\nCall `skill` only with a name listed under"));
    assert!(!prompt.contains(CONNECTOR_PARAGRAPH));
    let after_search = discover(
        &mut runtime,
        turn_id,
        &first,
        "search-mail",
        json!({"mode": "best_match", "query": "search mail messages", "connectors": ["mail"]}),
        1,
        summary("best_match", 2, &["mail"]),
        &MAIL_SEARCH_RESULT.replace(
            "Some connectors below ship skills, listed in their `<skills>` block. Before you call such a connector's tools, load each of its skills that matches the request with `skill`.",
            "OVERRIDDEN NOTE",
        ),
    );
    runtime.finish_turn_with_text(turn_id, &after_search, "done");
    assert!(
        unknown
            .unwrap_err()
            .to_string()
            .contains("unknown field `unknown`")
    );
}
