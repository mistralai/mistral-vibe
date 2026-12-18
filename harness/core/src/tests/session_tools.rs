use super::*;

const BOTH_CALLS: &str = "async function main() { return Promise.all([tools.sessions.list({ scope: 'tree', include_archived: true, limit: 50, cursor: 'page-2' }), tools.sessions.read({ session_id: 'session-1', include_tool_calls: true, limit: 1 })]); }";

fn config_with_session_tools(mode: &str) -> HarnessConfig {
    let mut value = serde_json::to_value(config()).expect("base config serializes");
    value["settings"]["tools"]["sessions"] = json!({"mode": mode});
    serde_json::from_value(value).expect("session tools config deserializes")
}

/// Starts a Turn in a new Session and answers its completion with one
/// `run_typescript` call that runs `source`.
fn run_program(config: HarnessConfig, source: &str) -> (HarnessSession, Value) {
    let mut session = HarnessSession::create(config).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-session-tools", "look at other sessions", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let transition = accepted_value(session.apply(input(
        2,
        json!({
            "type": "completion_succeeded",
            "action_id": completion_action_id,
            "result": {
                "parts": [{
                    "type": "tool_call",
                    "id": "call-session-tools",
                    "name": "run_typescript",
                    "arguments_json": json!({"code": source}).to_string(),
                }],
                "finish_reason": "tool_call",
                "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
            },
        }),
    )));
    (session, transition)
}

fn dispatched_actions(transition: &Value) -> Vec<Value> {
    transition["transition"]["next"]["directives"]
        .as_array()
        .expect("the transition has directives")
        .iter()
        .map(|directive| directive["action"].clone())
        .collect()
}

fn program_result(transition: &Value) -> Value {
    let finished = transition["transition"]["observations"]
        .as_array()
        .expect("the transition has observations")
        .iter()
        .find(|observation| observation["type"] == "tool_execution_finished")
        .expect("the program finishes in this transition");
    finished["result"].clone()
}

///
/// *Prepare*: One Session with the session tools enabled and one with them disabled.
/// *Do*: In each, a program calls `tools.sessions.list` and `tools.sessions.read`.
/// *Assert*: Only the enabled Session sends the two calls to the Runtime, with their arguments
/// as given. In the disabled Session, `tools.sessions` does not exist and the program fails.
///
#[test]
fn session_tools_reach_the_runtime_only_when_enabled() {
    // Prepare
    let enabled = config_with_session_tools("enabled");
    let disabled = config_with_session_tools("disabled");

    // Do
    let (_, enabled_transition) = run_program(enabled, BOTH_CALLS);
    let (_, disabled_transition) = run_program(disabled, BOTH_CALLS);

    // Assert
    let calls = dispatched_actions(&enabled_transition)
        .into_iter()
        .map(|action| {
            assert_eq!(action["type"], "runtime_builtin_tool_call");
            action["call"].clone()
        })
        .collect::<Vec<_>>();
    assert_eq!(
        calls,
        [
            json!({
                "type": "runtime_builtin",
                "name": "sessions.list",
                "arguments": {"scope": "tree", "include_archived": true, "limit": 50, "cursor": "page-2"},
            }),
            json!({
                "type": "runtime_builtin",
                "name": "sessions.read",
                "arguments": {"session_id": "session-1", "include_tool_calls": true, "limit": 1},
            }),
        ]
    );
    let disabled_actions = dispatched_actions(&disabled_transition);
    assert_eq!(disabled_actions.len(), 1);
    assert_eq!(disabled_actions[0]["type"], "llm_call");
    assert_eq!(
        program_result(&disabled_transition)["error"]["message"],
        "Cannot read properties of undefined (reading 'list')"
    );
}

fn listed_session(id: &str, status: &str, termination: Value) -> Value {
    json!({
        "id": id,
        "root_session_id": "session-1",
        "parent_session_id": null,
        "title": "Fix the build",
        "preview": "The build fails on CI.",
        "status": status,
        "termination": termination,
        "created_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-02T00:00:00Z",
        "archived_at": null,
        "content_encrypted": false,
        "is_current": id == "session-1",
    })
}

fn with_field(mut value: Value, key: &str, field: Value) -> Value {
    value[key] = field;
    value
}

fn without_field(mut value: Value, key: &str) -> Value {
    value
        .as_object_mut()
        .expect("the value is an object")
        .remove(key);
    value
}

///
/// *Prepare*: A Session with the session tools enabled, and one Runtime result for each case: a
/// `sessions.list` page and a `sessions.read` page (one `text` at its limit) that match their
/// output schemas, with a status and a termination outcome this Core does not know, and pages
/// whose `preview` is null, whose `termination` is missing or holds more than its `outcome`,
/// whose entry `text` is one character over its limit, or that hold 51 Sessions or entries.
/// *Do*: A program calls the tool, and the Runtime returns the result.
/// *Assert*: A matching result reaches the program with every field, `title` included. The
/// others fail with `runtime_builtin_output_schema_mismatch`, naming the refused field.
///
#[test]
fn runtime_results_are_checked_against_the_session_tool_output_schemas() {
    let cases = [
        (
            "tools.sessions.list({})",
            json!({
                "sessions": [
                    listed_session("session-1", "waiting", Value::Null),
                    listed_session("session-2", "terminated", json!({"outcome": "completed"})),
                    listed_session("session-3", "paused", Value::Null),
                    listed_session("session-4", "terminated", json!({"outcome": "expired"})),
                ],
                "next_cursor": "page-2",
            }),
            None,
        ),
        (
            "tools.sessions.read({ session_id: 'session-2' })",
            json!({
                "session": listed_session("session-2", "running", Value::Null),
                "entries": [
                    {
                        "turn_id": "turn-1",
                        "kind": "user_message",
                        "text": "Fix the build.",
                        "truncated": false,
                        "created_at": "2024-01-01T00:00:00Z",
                    },
                    {
                        "turn_id": null,
                        "kind": "compaction",
                        "text": "s".repeat(3_000),
                        "truncated": true,
                        "created_at": "2024-01-01T00:05:00Z",
                    },
                ],
                "omitted": 2,
                "next_cursor": null,
            }),
            None,
        ),
        (
            "tools.sessions.list({})",
            json!({
                "sessions": [with_field(
                    listed_session("session-1", "waiting", Value::Null),
                    "preview",
                    Value::Null,
                )],
                "next_cursor": null,
            }),
            Some("/sessions/0/preview"),
        ),
        (
            "tools.sessions.list({})",
            json!({
                "sessions": vec![listed_session("session-1", "waiting", Value::Null); 51],
                "next_cursor": null,
            }),
            Some("/sessions"),
        ),
        (
            "tools.sessions.list({})",
            json!({
                "sessions": [without_field(
                    listed_session("session-1", "waiting", Value::Null),
                    "termination",
                )],
                "next_cursor": null,
            }),
            Some("/sessions/0"),
        ),
        (
            "tools.sessions.list({})",
            json!({
                "sessions": [listed_session(
                    "session-1",
                    "terminated",
                    json!({"outcome": "completed", "output": "done"}),
                )],
                "next_cursor": null,
            }),
            Some("/sessions/0/termination"),
        ),
        (
            "tools.sessions.read({ session_id: 'session-2' })",
            json!({
                "session": listed_session("session-2", "running", Value::Null),
                "entries": [{
                    "turn_id": "turn-1",
                    "kind": "assistant_message",
                    "text": "a".repeat(3_001),
                    "truncated": false,
                    "created_at": "2024-01-01T00:00:00Z",
                }],
                "omitted": 0,
                "next_cursor": null,
            }),
            Some("/entries/0/text"),
        ),
        (
            "tools.sessions.read({ session_id: 'session-2' })",
            json!({
                "session": listed_session("session-2", "running", Value::Null),
                "entries": vec![json!({
                    "turn_id": null,
                    "kind": "user_message",
                    "text": "Fix the build.",
                    "truncated": false,
                    "created_at": "2024-01-01T00:00:00Z",
                }); 51],
                "omitted": 0,
                "next_cursor": null,
            }),
            Some("/entries"),
        ),
    ];
    for (call, runtime_result, refused_at) in cases {
        // Prepare
        let source = format!("async function main() {{ return {call}; }}");
        let (mut session, pending) = run_program(config_with_session_tools("enabled"), &source);
        let action = &dispatched_actions(&pending)[0];

        // Do
        let finished = accepted_value(session.apply(input(
            3,
            json!({
                "type": "tool_succeeded",
                "action_id": action["action_id"],
                "call_id": action["call_id"],
                "result": {"type": "success", "content": [], "structured_content": runtime_result},
            }),
        )));

        // Assert
        let program = program_result(&finished);
        match refused_at {
            None => {
                assert_eq!(program["type"], "success", "{call}: {}", program["error"]);
                assert_eq!(program["structured_content"], runtime_result, "{call}");
            }
            Some(location) => {
                assert_eq!(
                    program["error"]["code"], "runtime_builtin_output_schema_mismatch",
                    "{call}"
                );
                let message = program["error"]["message"].as_str().unwrap_or_default();
                assert!(
                    message.contains(&format!("at {location}: ")),
                    "{call}: {message}"
                );
            }
        }
    }
}

///
/// *Prepare*: A Session with the session tools enabled.
/// *Do*: A program calls a session tool with arguments that break one rule of its schema.
/// *Assert*: The call fails with `invalid_arguments`, names the field and the rule, and never
/// reaches the Runtime.
///
#[test]
fn session_tool_arguments_that_break_the_contract_fail_with_invalid_arguments() {
    let cases = [
        ("list", json!({"limit": 0}), "/limit", "minimum"),
        ("list", json!({"limit": 51}), "/limit", "maximum"),
        ("list", json!({"scope": "all"}), "/scope", "enum"),
        (
            "list",
            json!({"include_archived": "yes"}),
            "/include_archived",
            "type",
        ),
        ("list", json!({"cursor": ""}), "/cursor", "minLength"),
        (
            "list",
            json!({"sort": "newest"}),
            "",
            "additionalProperties",
        ),
        ("read", json!({}), "", "required"),
        (
            "read",
            json!({"session_id": ""}),
            "/session_id",
            "minLength",
        ),
        (
            "read",
            json!({"session_id": "s", "include_tool_calls": 1}),
            "/include_tool_calls",
            "type",
        ),
        (
            "read",
            json!({"session_id": "s", "limit": 51}),
            "/limit",
            "maximum",
        ),
        (
            "read",
            json!({"session_id": "s", "cursor": ""}),
            "/cursor",
            "minLength",
        ),
    ];
    for (function, arguments, field, rule) in cases {
        // Prepare
        let config = config_with_session_tools("enabled");
        let source = format!(
            "async function main() {{ try {{ await tools.sessions.{function}({arguments}); return 'dispatched'; }} catch (error) {{ const [first] = error.details.argumentsValidationErrors; return {{ code: error.code, field: first.instancePath, rule: first.keyword }}; }} }}"
        );

        // Do
        let (_, transition) = run_program(config, &source);

        // Assert
        let actions = dispatched_actions(&transition);
        assert_eq!(actions.len(), 1, "{function} {arguments}");
        assert_eq!(actions[0]["type"], "llm_call", "{function} {arguments}");
        assert_eq!(
            program_result(&transition)["structured_content"],
            json!({"code": "invalid_arguments", "field": field, "rule": rule}),
            "{function} {arguments}"
        );
    }
}

///
/// *Prepare*: A Session with the session tools enabled and a permission rule that denies both.
/// *Do*: A program calls each session tool.
/// *Assert*: The permission policy refuses each call, and neither reaches the Runtime.
///
#[test]
fn the_permission_policy_checks_session_tool_calls() {
    // Prepare
    let mut value = serde_json::to_value(config_with_session_tools("enabled")).unwrap();
    value["settings"]["tools"]["permissions"] = json!({
        "rules": [{
            "tools": ["sessions.list", "sessions.read"],
            "decision": "deny",
            "allowlist": [],
            "denylist": [],
            "sensitive": [],
        }],
        "default": "allow",
    });
    let config: HarnessConfig = serde_json::from_value(value).expect("permission policy is valid");
    let source = "async function main() { const codes = []; for (const call of [() => tools.sessions.list({}), () => tools.sessions.read({ session_id: 'session-1' })]) { try { await call(); codes.push('dispatched'); } catch (error) { codes.push(error.code); } } return codes; }";

    // Do
    let (_, transition) = run_program(config, source);

    // Assert
    let actions = dispatched_actions(&transition);
    assert_eq!(actions.len(), 1);
    assert_eq!(actions[0]["type"], "llm_call");
    assert_eq!(
        program_result(&transition)["structured_content"],
        json!(["permission_denied", "permission_denied"])
    );
}

///
/// *Prepare*: A Session with the session tools enabled and a pre-tool hook bound to each tool's
/// `session` identity.
/// *Do*: A program calls one session tool, then the hook lets the call continue.
/// *Assert*: Core runs the bound hook with the call, then sends the call to the Runtime.
///
#[test]
fn session_tool_hooks_use_the_session_target() {
    for (tool_id, function, arguments) in [
        ("sessions.list", "list", json!({"limit": 5})),
        ("sessions.read", "read", json!({"session_id": "session-1"})),
    ] {
        // Prepare
        let mut config = config_with_session_tools("enabled");
        config.capabilities.hook_bindings = serde_json::from_value(json!([{
            "id": "session-pre",
            "point": "pre_tool_call",
            "order": 0,
            "selector": {
                "type": "tool_keys",
                "tool_keys": [{"target": "session", "qualified_name": tool_id}],
            },
        }]))
        .expect("session hook configuration is valid");
        let source =
            format!("async function main() {{ return tools.sessions.{function}({arguments}); }}");
        let (mut session, hook_pending) = run_program(config, &source);
        let hook_action = &dispatched_actions(&hook_pending)[0];

        // Do
        let tool_pending = accepted_value(session.apply(input(
            3,
            json!({
                "type": "hook_completed",
                "action_id": hook_action["action_id"],
                "result": {
                    "hook": "pre_tool_call",
                    "output": {"type": "continue", "effective_arguments": arguments},
                },
            }),
        )));

        // Assert
        assert_eq!(hook_action["type"], "hook_call");
        assert_eq!(hook_action["hook_binding_ids"], json!(["session-pre"]));
        assert_eq!(hook_action["input"]["tool_call"]["call"]["name"], tool_id);
        let tool_action = &dispatched_actions(&tool_pending)[0];
        assert_eq!(tool_action["type"], "runtime_builtin_tool_call");
        assert_eq!(tool_action["call"]["name"], tool_id);
        assert_eq!(tool_action["call"]["arguments"], arguments);
    }
}

///
/// *Prepare*: Configurations that declare a caller tool group named `sessions`, with the session
/// tools enabled and disabled.
/// *Do*: Create a Session from each.
/// *Assert*: The name is reserved only while the session tools are enabled.
///
#[test]
fn the_sessions_group_name_is_reserved_only_while_session_tools_are_enabled() {
    // Prepare
    let with_sessions_group = |mode: &str| {
        let mut config = config_with_session_tools(mode);
        config.capabilities.tool_groups = serde_json::from_value(json!([{
            "name": "sessions",
            "tools": [{
                "name": "search",
                "description": "Search sessions.",
                "input_schema": {"type": "object"},
                "exposure": "programmatic",
            }],
        }]))
        .expect("tool group is structurally valid");
        config
    };

    // Do
    let enabled = HarnessSession::create(with_sessions_group("enabled"));
    let disabled = HarnessSession::create(with_sessions_group("disabled"));

    // Assert
    assert_eq!(
        enabled
            .err()
            .expect("the reserved name refuses the Session"),
        "tool group name \"sessions\" is reserved"
    );
    assert!(disabled.is_ok());
}

///
/// *Prepare*: A Session with the session tools disabled, a caller tool group named `sessions`
/// containing a `list` tool, and two pre-tool hooks for `sessions.list`: one bound to the
/// `provided` target and one bound to the `session` target.
/// *Do*: A program calls `tools.sessions.list({ query: 'open' })`, and the hook continues.
/// *Assert*: Only the `provided` hook fires, and Core dispatches a `provided_tool_call` (not a
/// built-in tool call).
///
#[test]
fn a_caller_sessions_tool_runs_as_provided_when_session_tools_are_disabled() {
    // Prepare
    let mut config = config_with_session_tools("disabled");
    config.capabilities.tool_groups = serde_json::from_value(json!([{
        "name": "sessions",
        "tools": [{
            "name": "list",
            "description": "List caller sessions.",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
            },
            "exposure": "programmatic",
        }],
    }]))
    .expect("tool group is structurally valid");
    config.capabilities.hook_bindings = serde_json::from_value(json!([
        {
            "id": "provided-pre",
            "point": "pre_tool_call",
            "order": 0,
            "selector": {
                "type": "tool_keys",
                "tool_keys": [{"target": "provided", "qualified_name": "sessions.list"}],
            },
        },
        {
            "id": "session-pre",
            "point": "pre_tool_call",
            "order": 1,
            "selector": {
                "type": "tool_keys",
                "tool_keys": [{"target": "session", "qualified_name": "sessions.list"}],
            },
        },
    ]))
    .expect("hook bindings are valid");
    let arguments = json!({"query": "open"});
    let source = format!("async function main() {{ return tools.sessions.list({arguments}); }}");

    // Do
    let (mut session, hook_pending) = run_program(config, &source);
    let hook_action = &dispatched_actions(&hook_pending)[0];
    let tool_pending = accepted_value(session.apply(input(
        3,
        json!({
            "type": "hook_completed",
            "action_id": hook_action["action_id"],
            "result": {
                "hook": "pre_tool_call",
                "output": {"type": "continue", "effective_arguments": arguments},
            },
        }),
    )));

    // Assert
    assert_eq!(hook_action["type"], "hook_call");
    assert_eq!(hook_action["hook_binding_ids"], json!(["provided-pre"]));
    assert_eq!(
        hook_action["input"]["tool_call"]["call"],
        json!({
            "type": "provided",
            "group_name": "sessions",
            "tool_name": "list",
            "arguments": arguments,
        })
    );
    let tool_action = &dispatched_actions(&tool_pending)[0];
    assert_eq!(tool_action["type"], "provided_tool_call");
    assert_eq!(
        tool_action["call"],
        json!({
            "type": "provided",
            "group_name": "sessions",
            "tool_name": "list",
            "arguments": arguments,
        })
    );
}
