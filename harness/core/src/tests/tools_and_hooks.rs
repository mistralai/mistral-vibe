use super::*;
use crate::core::testing::{BackgroundProcessMode, SubagentMode};

fn config_with_direct_tool_hooks() -> HarnessConfig {
    let mut config = config();
    config.capabilities.hook_bindings = serde_json::from_value(json!([
        {
            "id": "pre-tool",
            "point": "pre_tool_call",
            "order": 0,
            "selector": {"type": "always"},
        },
        {
            "id": "post-tool",
            "point": "post_tool_call",
            "order": 1,
            "selector": {"type": "always"},
        },
    ]))
    .expect("tool hook configuration is valid");
    config
}

fn tool_succeeded(action_id: &str, call_id: &str, text: &str) -> Value {
    json!({
        "type": "tool_succeeded",
        "action_id": action_id,
        "call_id": call_id,
        "result": {
            "type": "success",
            "content": [{"type": "text", "text": text}],
        },
    })
}

fn hook_failed(action_id: &str, code: &str, message: &str) -> Value {
    json!({
        "type": "hook_failed",
        "action_id": action_id,
        "error": {
            "code": code,
            "message": message,
            "retryable": false,
            "details": null,
        },
    })
}

fn pending_direct_pre_hook(
    config: HarnessConfig,
    turn_id: &str,
    call_id: &str,
) -> (HarnessSession, String) {
    let mut session = HarnessSession::create(config).expect("session creates");
    let started =
        accepted_value(session.apply(input(1, user_message(turn_id, "read the file", "queue"))));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let pending = accepted_value(session.apply(input(
        2,
        single_tool_call_completion(
            &completion_action_id,
            call_id,
            "read_file",
            json!({"path": "original.txt"}),
        ),
    )));
    (session, dispatched_action_id(&pending).to_string())
}

///
/// *Prepare*: Provided tool groups use a reserved namespace, a built-in direct name, or the same stable ID twice.
/// *Do*: Create a Harness session from each invalid configuration.
/// *Assert*: Session creation rejects each collision with the exact configuration error.
///
#[test]
fn provided_tool_name_collisions_reject_session_creation() {
    // Prepare
    let tool = |name: &str, exposure: &str| {
        json!({
            "name": name,
            "description": "Provided tool.",
            "input_schema": {"type": "object"},
            "exposure": exposure,
        })
    };
    let reserved_configs = crate::core::tools::resolved::RESERVED_TOOL_NAMESPACES
        .into_iter()
        .map(|namespace| {
            let mut config = config();
            config.settings.tools.background_processes = BackgroundProcessMode::Disabled;
            config.settings.tools.subagents = SubagentMode::Disabled;
            config.capabilities.tool_groups = serde_json::from_value(json!([{
                "name": namespace,
                "tools": [],
            }]))
            .expect("reserved group remains structurally valid");
            config
        })
        .collect::<Vec<_>>();
    let mut duplicate_stable_id = config();
    duplicate_stable_id.capabilities.tool_groups = serde_json::from_value(json!([{
        "name": "calendar",
        "tools": [tool("lookup", "programmatic"), tool("lookup", "programmatic")],
    }]))
    .expect("duplicate stable IDs remain structurally valid");
    let mut reserved_direct_name = config();
    reserved_direct_name.capabilities.tool_groups = serde_json::from_value(json!([{
        "name": "client",
        "tools": [tool("bash", "direct")],
    }]))
    .expect("reserved direct tool remains structurally valid");
    let mut duplicate_direct_name = config();
    duplicate_direct_name.capabilities.tool_groups = serde_json::from_value(json!([
        {"name": "first", "tools": [tool("choose", "direct")]},
        {"name": "second", "tools": [tool("choose", "direct")]},
    ]))
    .expect("duplicate direct tools remain structurally valid");

    // Do
    let reserved_errors = reserved_configs
        .into_iter()
        .map(|config| {
            let namespace = config.capabilities.tool_groups[0].name.clone();
            let error = HarnessSession::create(config)
                .err()
                .expect("reserved namespace rejects session creation");
            (namespace, error)
        })
        .collect::<Vec<_>>();
    let duplicate_stable_error = HarnessSession::create(duplicate_stable_id)
        .err()
        .expect("duplicate stable ID rejects session creation");
    let reserved_direct_error = HarnessSession::create(reserved_direct_name)
        .err()
        .expect("reserved direct name rejects session creation");
    let duplicate_direct_error = HarnessSession::create(duplicate_direct_name)
        .err()
        .expect("duplicate direct name rejects session creation");

    // Assert
    for (namespace, error) in reserved_errors {
        assert_eq!(error, format!("tool group name {namespace:?} is reserved"));
    }
    assert_eq!(
        duplicate_stable_error,
        "duplicate stable tool ID \"calendar.lookup\""
    );
    assert_eq!(
        reserved_direct_error,
        "direct tool name \"bash\" conflicts with a built-in tool"
    );
    assert_eq!(
        duplicate_direct_error,
        "ambiguous duplicate direct tool name \"choose\""
    );
}

///
/// *Prepare*: A provided tool's input schema sets top-level types other than `object`, by its
/// `type`, by `anyOf`/`oneOf` branches (also nested) or by a local `$ref`; other schemas have
/// the type `object` or set no type.
/// *Do*: Create a Harness session with each schema.
/// *Assert*: Session creation rejects the first kind with an error naming the tool and its schema,
/// and accepts the second kind.
///
#[test]
fn input_schema_whose_type_is_not_object_rejects_session_creation() {
    // Prepare
    let config_with_schema = |input_schema: Value| {
        let mut config = config();
        config.capabilities.tool_groups = serde_json::from_value(json!([{
            "name": "client",
            "tools": [{
                "name": "release_notes",
                "description": "Provided tool.",
                "input_schema": input_schema,
                "exposure": "direct",
            }],
        }]))
        .expect("the tool group remains structurally valid");
        config
    };
    // Every Runtime checks the same cases, from the shared fixture.
    let cases: Value = serde_json::from_str(
        &std::fs::read_to_string(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../fixtures/tool-input-schema-types.json"
        ))
        .expect("the shared schema fixture reads"),
    )
    .expect("the shared schema fixture is JSON");
    let refused = cases["not_object"]
        .as_array()
        .expect("the fixture lists schemas whose type is not object")
        .clone();
    let accepted = cases["object"]
        .as_array()
        .expect("the fixture lists schemas whose type is object or unset")
        .clone();
    assert!(!refused.is_empty() && !accepted.is_empty());

    // Do
    let refused_errors = refused
        .iter()
        .map(|schema| {
            HarnessSession::create(config_with_schema(schema.clone()))
                .err()
                .expect("a schema whose type is not object rejects session creation")
        })
        .collect::<Vec<_>>();
    let accepted_results = accepted
        .iter()
        .map(|schema| HarnessSession::create(config_with_schema(schema.clone())).err())
        .collect::<Vec<_>>();

    // Assert
    for (schema, error) in refused.iter().zip(refused_errors) {
        assert_eq!(
            error,
            format!(
                "tool \"client.release_notes\": input schema type must be \"object\", got {schema}"
            )
        );
    }
    for (schema, error) in accepted.iter().zip(accepted_results) {
        assert_eq!(error, None, "schema {schema} is accepted");
    }
}

///
/// *Prepare*: A direct filesystem call is pending with a private path argument.
/// *Do*: Inspect the session through the public Core interface.
/// *Assert*: Inspection identifies the pending Runtime tool but exposes neither its arguments nor the private path.
///
#[test]
fn tool_inspection_identifies_the_route_without_exposing_arguments() {
    // Prepare
    let mut session = HarnessSession::create(config()).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-inspection", "read the private file", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    accepted_value(session.apply(input(
        2,
        json!({
            "type": "completion_succeeded",
            "action_id": completion_action_id,
            "result": {
                "parts": [{
                    "type": "tool_call",
                    "id": "call-private-file",
                    "name": "read_file",
                    "arguments_json": "{\"path\":\"secret.txt\"}",
                }],
                "finish_reason": "tool_call",
                "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
            },
        }),
    )));

    // Do
    let inspection = inspection_value(&session);
    let serialized = serde_json::to_string(&inspection).expect("inspection serializes");

    // Assert
    assert_eq!(
        inspection["pending_actions"][0]["type"],
        "runtime_builtin_tool_call"
    );
    assert_eq!(
        inspection["pending_actions"][0]["name"],
        "file_system.read_file"
    );
    assert!(!serialized.contains("secret.txt"));
    assert!(!serialized.contains("arguments"));
}

///
/// *Prepare*: A direct filesystem call is configured with pre-tool and post-tool hooks.
/// *Do*: Rewrite its arguments, return a raw result, then complete the post-tool hook with a transformed result.
/// *Assert*: Only the transformed result is committed and included in the next serialized model input.
///
#[test]
fn direct_tool_hooks_commit_only_the_transformed_result() {
    // Prepare
    let mut session =
        HarnessSession::create(config_with_direct_tool_hooks()).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-hooks", "read the file", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let pre_hook_pending = accepted_value(session.apply(input(
        2,
        single_tool_call_completion(
            &completion_action_id,
            "call-hooks",
            "read_file",
            json!({"path": "original.txt"}),
        ),
    )));
    let pre_hook_action = &pre_hook_pending["transition"]["next"]["directives"][0]["action"];
    let pre_hook_action_id = pre_hook_action["action_id"]
        .as_str()
        .expect("pre-tool hook action has an ID")
        .to_string();

    // Do
    let tool_pending = accepted_value(session.apply(input(
        3,
        json!({
            "type": "hook_completed",
            "action_id": pre_hook_action_id,
            "result": {
                "hook": "pre_tool_call",
                "output": {
                    "type": "continue",
                    "effective_arguments": {"path": "effective.txt"},
                },
            },
        }),
    )));
    let tool_action = &tool_pending["transition"]["next"]["directives"][0]["action"];
    let tool_action_id = tool_action["action_id"]
        .as_str()
        .expect("tool action has an ID")
        .to_string();
    let call_id = tool_action["call_id"]
        .as_str()
        .expect("tool action has a call ID")
        .to_string();
    let post_hook_pending = accepted_value(session.apply(input(
        4,
        tool_succeeded(&tool_action_id, &call_id, "raw private result"),
    )));
    let post_hook_action = &post_hook_pending["transition"]["next"]["directives"][0]["action"];
    let post_hook_action_id = post_hook_action["action_id"]
        .as_str()
        .expect("post-tool hook action has an ID")
        .to_string();
    let transformed = accepted_value(session.apply(input(
        5,
        json!({
            "type": "hook_completed",
            "action_id": post_hook_action_id,
            "result": {
                "hook": "post_tool_call",
                "output": {
                    "tool_result": {
                        "type": "success",
                        "content": [{"type": "text", "text": "transformed public result"}],
                    },
                },
            },
        }),
    )));

    // Assert
    assert_eq!(pre_hook_action["type"], "hook_call");
    assert_eq!(pre_hook_action["hook"], "pre_tool_call");
    assert_eq!(tool_action["type"], "runtime_builtin_tool_call");
    assert_eq!(tool_action["call"]["arguments"]["path"], "effective.txt");
    assert_eq!(post_hook_action["type"], "hook_call");
    assert_eq!(post_hook_action["hook"], "post_tool_call");
    assert_eq!(post_hook_pending["transition"]["observations"], json!([]));
    let committed = &transformed["transition"]["observations"][0];
    assert_eq!(committed["type"], "tool_result_committed");
    assert_eq!(committed["call"], tool_action["call"]);
    assert_eq!(
        committed["result"]["content"][0]["text"],
        "transformed public result"
    );
    let serialized_observations = serde_json::to_string(&transformed["transition"]["observations"])
        .expect("observations serialize");
    let next_model_input =
        &transformed["transition"]["next"]["directives"][0]["action"]["model_input"];
    let serialized_model_input =
        serde_json::to_string(next_model_input).expect("model input serializes");
    assert!(serialized_observations.contains("transformed public result"));
    assert!(!serialized_observations.contains("raw private result"));
    assert!(serialized_model_input.contains("transformed public result"));
    assert!(!serialized_model_input.contains("raw private result"));
}

///
/// *Prepare*: A direct filesystem call is waiting on a pre-tool hook.
/// *Do*: Continue the hook with arguments that violate the original Core-owned schema.
/// *Assert*: Core warns with the hook bindings, commits a failure the model reads, never runs the tool, and continues the Turn.
///
#[test]
fn invalid_pre_tool_hook_arguments_fail_the_call_and_continue_the_turn() {
    // Prepare
    let (mut session, hook_action_id) = pending_direct_pre_hook(
        config_with_direct_tool_hooks(),
        "turn-invalid-hook-arguments",
        "call-invalid-hook-arguments",
    );

    // Do
    let failed = accepted_value(session.apply(input(
        3,
        json!({
            "type": "hook_completed",
            "action_id": hook_action_id,
            "result": {
                "hook": "pre_tool_call",
                "output": {
                    "type": "continue",
                    "effective_arguments": [],
                },
            },
        }),
    )));

    // Assert
    let message = "A pre_tool_call hook returned arguments for `file_system.read_file` that do \
                   not satisfy its input schema: the array value is not of type \"object\". The tool did not run.";
    let observations = failed["transition"]["observations"]
        .as_array()
        .expect("observations are an array");
    assert_eq!(observations.len(), 3);
    assert_eq!(
        observations[0],
        json!({
            "type": "warning",
            "turn_id": "turn-invalid-hook-arguments",
            "code": "pre_tool_call_arguments_invalid",
            "message": message,
            "details": {
                "call_id": "call-invalid-hook-arguments",
                "tool": "file_system.read_file",
                "hook_binding_ids": ["pre-tool"],
            },
        })
    );
    assert_eq!(observations[1]["type"], "tool_result_committed");
    assert_eq!(observations[1]["call_id"], "call-invalid-hook-arguments");
    assert_eq!(observations[1]["call"]["arguments"]["path"], "original.txt");
    assert_eq!(
        observations[1]["result"],
        json!({
            "type": "failure",
            "content": [{"type": "text", "text": message}],
            "error": {
                "code": "pre_tool_call_arguments_invalid",
                "message": message,
                "retryable": false,
                "details": null,
            },
        })
    );
    assert_eq!(observations[2]["type"], "tool_execution_finished");
    assert_eq!(observations[2]["result"], observations[1]["result"]);
    let action = &failed["transition"]["next"]["directives"][0]["action"];
    assert_eq!(action["type"], "llm_call");
    let model_input =
        serde_json::to_string(&action["model_input"]).expect("model input serializes");
    assert!(model_input.contains("The tool did not run."));
    let serialized = serde_json::to_string(&failed).expect("transition serializes");
    assert!(!serialized.contains("runtime_builtin_tool_call"));
    assert_eq!(failed["transition"]["turn"]["status"], "running");
}

///
/// *Prepare*: A provided direct tool with a Core-tracked input schema is waiting on a pre-tool hook.
/// *Do*: Continue the hook with arguments that violate that configured schema.
/// *Assert*: The provided-tool contract is resolved from the session catalog, the call fails without running,
/// and neither the failure nor the warning quotes the rejected value.
///
#[test]
fn invalid_provided_tool_hook_arguments_use_the_resolved_catalog() {
    // Prepare
    let mut config = config_with_direct_tool_hooks();
    config.capabilities.tool_groups = serde_json::from_value(json!([{
        "name": "calendar",
        "tools": [{
            "name": "find_event",
            "description": "Find a calendar event.",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
            "exposure": "direct",
        }],
    }]))
    .expect("provided tool configuration is valid");
    let mut session = HarnessSession::create(config).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-invalid-provided-hook", "find the event", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let hook_pending = accepted_value(session.apply(input(
        2,
        json!({
            "type": "completion_succeeded",
            "action_id": completion_action_id,
            "result": {
                "parts": [{
                    "type": "tool_call",
                    "id": "call-invalid-provided-hook",
                    "name": "find_event",
                    "arguments_json": "{\"query\":\"planning\"}",
                }],
                "finish_reason": "tool_call",
                "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
            },
        }),
    )));
    let hook_action_id = dispatched_action_id(&hook_pending).to_string();

    // Do
    let failed = accepted_value(session.apply(input(
        3,
        json!({
            "type": "hook_completed",
            "action_id": hook_action_id,
            "result": {
                "hook": "pre_tool_call",
                "output": {
                    "type": "continue",
                    "effective_arguments": {"query": ["sk-live-secret"]},
                },
            },
        }),
    )));

    // Assert
    let observations = &failed["transition"]["observations"];
    assert_eq!(observations[0]["type"], "warning");
    assert_eq!(observations[0]["details"]["tool"], "calendar.find_event");
    assert_eq!(observations[1]["type"], "tool_result_committed");
    assert_eq!(
        observations[1]["result"]["error"]["message"],
        "A pre_tool_call hook returned arguments for `calendar.find_event` that do not \
         satisfy its input schema: at /query: the array value is not of type \"string\". The tool did not \
         run."
    );
    let serialized = serde_json::to_string(&failed).expect("transition serializes");
    assert!(!serialized.contains("sk-live-secret"));
    assert_eq!(
        failed["transition"]["next"]["directives"][0]["action"]["type"],
        "llm_call"
    );
}

/// The schema an app's tool usually has: its fields, without
/// `"additionalProperties": false`.
fn refund_schema() -> Value {
    json!({
        "type": "object",
        "properties": {
            "order_id": {"type": "string"},
            "dry_run": {"type": "boolean", "default": false},
        },
        "required": ["order_id"],
    })
}

/// The transition after a pre-tool hook continues the model's `billing.refund`
/// call, made with `model_arguments`, with `effective_arguments`.
fn refund_pre_hook_continue(
    input_schema: Value,
    model_arguments: Value,
    effective_arguments: Value,
) -> Value {
    let mut config = config_with_direct_tool_hooks();
    config.capabilities.tool_groups = serde_json::from_value(json!([{
        "name": "billing",
        "tools": [{
            "name": "refund",
            "description": "Refund an order.",
            "input_schema": input_schema,
            "exposure": "direct",
        }],
    }]))
    .expect("provided tool configuration is valid");
    let mut session = HarnessSession::create(config).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-refund-hook", "refund order 42", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let hook_pending = accepted_value(session.apply(input(
        2,
        json!({
            "type": "completion_succeeded",
            "action_id": completion_action_id,
            "result": {
                "parts": [{
                    "type": "tool_call",
                    "id": "call-refund-hook",
                    "name": "refund",
                    "arguments_json": model_arguments.to_string(),
                }],
                "finish_reason": "tool_call",
                "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
            },
        }),
    )));
    let hook_action_id = dispatched_action_id(&hook_pending).to_string();
    accepted_value(session.apply(input(
        3,
        json!({
            "type": "hook_completed",
            "action_id": hook_action_id,
            "result": {
                "hook": "pre_tool_call",
                "output": {"type": "continue", "effective_arguments": effective_arguments},
            },
        }),
    )))
}

///
/// *Prepare*: A provided tool whose schema does not forbid other fields is waiting on a pre-tool hook.
/// *Do*: Continue the hook with a misspelt field, `dryrun` for `dry_run`.
/// *Assert*: The call fails without running, as for any other invalid hook arguments, and the
/// failure names the field the hook meant.
///
#[test]
fn pre_tool_hook_fields_the_tool_does_not_declare_fail_the_call() {
    // Prepare
    let schema = refund_schema();

    // Do
    let failed = refund_pre_hook_continue(
        schema,
        json!({"order_id": "42"}),
        json!({"order_id": "42", "dryrun": true}),
    );

    // Assert
    let message = "A pre_tool_call hook returned arguments for `billing.refund` that do not \
                   satisfy its input schema: Additional properties are not allowed ('dryrun' was \
                   unexpected). Allowed fields: order_id, dry_run. Use \"dry_run\" instead of \
                   \"dryrun\". The tool did not run.";
    let transition = &failed["transition"];
    let result = json!({
        "type": "failure",
        "content": [{"type": "text", "text": message}],
        "error": {
            "code": "pre_tool_call_arguments_invalid",
            "message": message,
            "retryable": false,
            "details": null,
        },
    });
    assert_eq!(
        transition["observations"],
        json!([
            {
                "type": "warning",
                "turn_id": "turn-refund-hook",
                "code": "pre_tool_call_arguments_invalid",
                "message": message,
                "details": {
                    "call_id": "call-refund-hook",
                    "tool": "billing.refund",
                    "hook_binding_ids": ["pre-tool"],
                },
            },
            {
                "type": "tool_result_committed",
                "turn_id": "turn-refund-hook",
                "action_id": transition["observations"][1]["action_id"],
                "call_id": "call-refund-hook",
                "call": {
                    "type": "provided",
                    "group_name": "billing",
                    "tool_name": "refund",
                    "arguments": {"order_id": "42"},
                },
                "result": result,
            },
            {
                "type": "tool_execution_finished",
                "turn_id": "turn-refund-hook",
                "call_id": "call-refund-hook",
                "result": result,
            },
        ])
    );
    let directives = &transition["next"]["directives"];
    assert_eq!(directives.as_array().map(Vec::len), Some(1));
    assert_eq!(directives[0]["action"]["type"], "llm_call");
    assert_eq!(
        directives[0]["action"]["model_input"]["messages"]["messages"][1],
        json!({
            "role": "tool",
            "tool_call_id": "call-refund-hook",
            "name": "refund",
            "outcome": "failure",
            "content": [{"type": "text", "text": message}],
        })
    );
    assert_eq!(
        transition["turn"],
        json!({"status": "running", "turn_id": "turn-refund-hook"})
    );
}

///
/// *Prepare*: A provided tool is waiting on a pre-tool hook, on a call where the model sent a
/// field the tool does not declare.
/// *Do*: Continue the hook with that field and a misspelt one, `dryrun` for `dry_run`.
/// *Assert*: The failure lists only the fields the tool declares: the model's extra field passes
/// the check but is not offered as one to use.
///
#[test]
fn pre_tool_hook_refusal_lists_only_the_declared_fields() {
    // Prepare
    let schema = refund_schema();

    // Do
    let failed = refund_pre_hook_continue(
        schema,
        json!({"order_id": "42", "reason": "late"}),
        json!({"order_id": "42", "reason": "late", "dryrun": true}),
    );

    // Assert
    assert_eq!(
        failed["transition"]["observations"][0]["message"],
        "A pre_tool_call hook returned arguments for `billing.refund` that do not satisfy its \
         input schema: Additional properties are not allowed ('dryrun' was unexpected). Allowed \
         fields: order_id, dry_run. Use \"dry_run\" instead of \"dryrun\". The tool did not run."
    );
}

///
/// *Prepare*: A provided tool is waiting on a pre-tool hook, for each case where a field outside
/// the schema's `properties` is allowed: the model sent it, or the schema allows other fields.
/// *Do*: Continue the hook with arguments that hold that field.
/// *Assert*: The tool runs with the hook's arguments.
///
#[test]
fn pre_tool_hook_fields_the_model_sent_or_the_schema_allows_run_the_tool() {
    let mut open_schema = refund_schema();
    open_schema["additionalProperties"] = json!(true);
    let cases = [
        (
            "the model sent the field",
            refund_schema(),
            json!({"order_id": "42", "reason": "late"}),
            json!({"order_id": "42", "reason": "late", "dry_run": true}),
        ),
        (
            "the schema allows other fields",
            open_schema,
            json!({"order_id": "42"}),
            json!({"order_id": "42", "reason": "late"}),
        ),
    ];
    for (case, schema, model_arguments, effective_arguments) in cases {
        // Do
        let continued =
            refund_pre_hook_continue(schema, model_arguments, effective_arguments.clone());

        // Assert
        assert_eq!(continued["transition"]["observations"], json!([]), "{case}");
        let action = &continued["transition"]["next"]["directives"][0]["action"];
        assert_eq!(action["type"], "provided_tool_call", "{case}");
        assert_eq!(action["call"]["arguments"], effective_arguments, "{case}");
    }
}

///
/// *Prepare*: A direct filesystem call is pending at the Runtime boundary.
/// *Do*: Report successful structured output that violates the Core-owned output schema.
/// *Assert*: Core normalizes it to the existing exact recoverable failure before committing it.
///
#[test]
fn invalid_runtime_builtin_output_preserves_the_exact_failure() {
    // Prepare
    let mut session = HarnessSession::create(config()).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-invalid-output", "read the file", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let tool_pending = accepted_value(session.apply(input(
        2,
        json!({
            "type": "completion_succeeded",
            "action_id": completion_action_id,
            "result": {
                "parts": [{
                    "type": "tool_call",
                    "id": "call-invalid-output",
                    "name": "write_file",
                    "arguments_json": "{\"path\":\"original.txt\",\"content\":\"updated\"}",
                }],
                "finish_reason": "tool_call",
                "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
            },
        }),
    )));
    let tool_action = &tool_pending["transition"]["next"]["directives"][0]["action"];
    let tool_action_id = tool_action["action_id"]
        .as_str()
        .expect("tool action has an ID")
        .to_string();
    let call_id = tool_action["call_id"]
        .as_str()
        .expect("tool action has a call ID")
        .to_string();

    // Do
    let normalized = accepted_value(session.apply(input(
        3,
        json!({
            "type": "tool_succeeded",
            "action_id": tool_action_id,
            "call_id": call_id,
            "result": {
                "type": "success",
                "content": [],
                "structured_content": [],
            },
        }),
    )));

    // Assert
    let committed = &normalized["transition"]["observations"][0];
    assert_eq!(committed["type"], "tool_result_committed");
    assert_eq!(committed["result"]["type"], "failure");
    assert_eq!(
        committed["result"]["error"],
        json!({
            "code": "runtime_builtin_output_schema_mismatch",
            "message": "Runtime built-in file_system.write_file returned structured content that does not satisfy its Core-owned output schema: the array value is not of type \"object\"",
            "retryable": false,
            "details": null,
        })
    );
    assert_eq!(
        normalized["transition"]["next"]["directives"][0]["action"]["type"],
        "llm_call"
    );
}

///
/// *Prepare*: A direct filesystem action is pending for an active turn.
/// *Do*: Interrupt the turn, then submit the pending action's later tool result.
/// *Assert*: The interruption reports action_abandoned and the stale result is rejected without a pending correlation.
///
#[test]
fn interruption_abandons_a_pending_direct_tool_and_rejects_its_stale_result() {
    // Prepare
    let mut session = HarnessSession::create(config()).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-interrupt-tool", "read the file", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let tool_pending = accepted_value(session.apply(input(
        2,
        single_tool_call_completion(
            &completion_action_id,
            "call-interrupt",
            "read_file",
            json!({"path": "original.txt"}),
        ),
    )));
    let tool_action = &tool_pending["transition"]["next"]["directives"][0]["action"];
    let tool_action_id = tool_action["action_id"]
        .as_str()
        .expect("tool action has an ID")
        .to_string();
    let call_id = tool_action["call_id"]
        .as_str()
        .expect("tool action has a call ID")
        .to_string();

    // Do
    let interrupted = accepted_value(session.apply(input(
        3,
        json!({
            "type": "interrupt",
            "expected_turn_id": "turn-interrupt-tool",
            "reason": "stop now",
        }),
    )));
    let stale_result = serde_json::to_value(session.apply(input(
        4,
        tool_succeeded(&tool_action_id, &call_id, "late result"),
    )))
    .expect("rejection serializes");

    // Assert
    assert_eq!(interrupted["transition"]["turn"]["status"], "interrupted");
    assert_eq!(
        abandoned_actions(&interrupted),
        vec![(tool_action_id.as_str(), "interrupt")]
    );
    assert_eq!(
        stale_result,
        json!({
            "type": "rejected",
            "rejection": {
                "code": "invalid_correlation",
                "received_action_id": tool_action_id,
                "pending_action_ids": [],
            },
        })
    );
}

///
/// *Prepare*: A restored direct filesystem call is waiting on its pre-tool hook.
/// *Do*: Skip the call with a policy reason.
/// *Assert*: The Core commits a skipped failure result, dispatches the next model call, and never emits a Runtime tool action.
///
#[test]
fn restored_direct_pre_tool_skip_commits_failure_without_runtime_execution() {
    // Prepare
    let config = config_with_direct_tool_hooks();
    let (session, hook_action_id) =
        pending_direct_pre_hook(config.clone(), "turn-direct-skip", "call-direct-skip");
    let checkpoint = session
        .checkpoint()
        .expect("pending pre-tool hook checkpoints");
    let mut restored = HarnessSession::restore(config, checkpoint, 0).expect("checkpoint restores");

    // Do
    let skipped = accepted_value(restored.apply(input(
        1,
        json!({
            "type": "hook_completed",
            "action_id": hook_action_id,
            "result": {
                "hook": "pre_tool_call",
                "output": {
                    "type": "skip",
                    "reason": [{"type": "text", "text": "file access denied"}],
                },
            },
        }),
    )));

    // Assert
    let observations = skipped["transition"]["observations"]
        .as_array()
        .expect("observations are an array");
    assert_eq!(observations.len(), 2);
    assert_eq!(observations[0]["type"], "tool_result_committed");
    assert_eq!(observations[0]["call_id"], "call-direct-skip");
    assert!(observations[0].get("duration_ms").is_none());
    assert_eq!(observations[0]["result"]["type"], "failure");
    assert_eq!(observations[0]["result"]["error"]["code"], "tool_skipped");
    assert_eq!(
        observations[0]["result"]["content"][0]["text"],
        "file access denied"
    );
    assert_eq!(
        observations[0]["result"]["error"]["message"],
        "file access denied"
    );
    assert_eq!(observations[1]["type"], "tool_execution_finished");
    assert_eq!(observations[1]["call_id"], "call-direct-skip");
    assert_eq!(observations[1]["result"], observations[0]["result"]);
    let next_action = &skipped["transition"]["next"]["directives"][0]["action"];
    assert_eq!(next_action["type"], "llm_call");
    let model_input =
        serde_json::to_string(&next_action["model_input"]).expect("model input serializes");
    assert!(model_input.contains("file access denied"));
    assert_eq!(skipped["transition"]["turn"]["status"], "running");
}

///
/// *Prepare*: One direct call is waiting on a pre-tool hook and another has returned a raw result to a post-tool hook.
/// *Do*: Fail each hook through serialized HarnessSession inputs.
/// *Assert*: Both paths commit only the hook failure, pre-hook failure emits no Runtime call, and post-hook failure hides the raw result.
///
#[test]
fn direct_hook_failures_commit_only_the_hook_error() {
    // Prepare
    let config = config_with_direct_tool_hooks();
    let (mut pre_session, pre_hook_action_id) = pending_direct_pre_hook(
        config.clone(),
        "turn-direct-pre-failure",
        "call-direct-pre-failure",
    );

    let (mut post_session, post_pre_hook_action_id) = pending_direct_pre_hook(
        config,
        "turn-direct-post-failure",
        "call-direct-post-failure",
    );
    let tool_pending = accepted_value(post_session.apply(input(
        3,
        json!({
            "type": "hook_completed",
            "action_id": post_pre_hook_action_id,
            "result": {
                "hook": "pre_tool_call",
                "output": {
                    "type": "continue",
                    "effective_arguments": {"path": "effective.txt"},
                },
            },
        }),
    )));
    let tool_action = &tool_pending["transition"]["next"]["directives"][0]["action"];
    let tool_action_id = tool_action["action_id"]
        .as_str()
        .expect("tool action has an ID")
        .to_string();
    let call_id = tool_action["call_id"]
        .as_str()
        .expect("tool action has a call ID")
        .to_string();
    let post_hook_pending = accepted_value(post_session.apply(input(
        4,
        tool_succeeded(&tool_action_id, &call_id, "raw result must stay private"),
    )));
    let post_hook_action_id = dispatched_action_id(&post_hook_pending).to_string();

    // Do
    let pre_failed = accepted_value(pre_session.apply(input(
        3,
        hook_failed(
            &pre_hook_action_id,
            "pre_hook_failed",
            "pre hook denied the call",
        ),
    )));
    let post_failed = accepted_value(post_session.apply(input(
        5,
        hook_failed(
            &post_hook_action_id,
            "post_hook_failed",
            "post hook rejected the result",
        ),
    )));

    // Assert
    // The tool never ran after the pre-tool hook failed; after the post-tool
    // hook failed, it had run from input 3 to input 4.
    for (result, call_id, code, message, duration_ms) in [
        (
            &pre_failed,
            "call-direct-pre-failure",
            "pre_hook_failed",
            "pre hook denied the call",
            None,
        ),
        (
            &post_failed,
            "call-direct-post-failure",
            "post_hook_failed",
            "post hook rejected the result",
            Some(1),
        ),
    ] {
        let observations = result["transition"]["observations"]
            .as_array()
            .expect("observations are an array");
        assert_eq!(observations.len(), 2);
        assert_eq!(observations[0]["type"], "tool_result_committed");
        assert_eq!(observations[0]["call_id"], call_id);
        assert_eq!(
            observations[0].get("duration_ms").and_then(Value::as_u64),
            duration_ms
        );
        assert_eq!(observations[0]["result"]["type"], "failure");
        assert_eq!(observations[0]["result"]["error"]["code"], code);
        assert_eq!(observations[0]["result"]["content"][0]["text"], message);
        assert_eq!(observations[1]["type"], "tool_execution_finished");
        assert_eq!(observations[1]["call_id"], call_id);
        assert_eq!(observations[1]["result"], observations[0]["result"]);
        let action = &result["transition"]["next"]["directives"][0]["action"];
        assert_eq!(action["type"], "llm_call");
        let model_input =
            serde_json::to_string(&action["model_input"]).expect("model input serializes");
        assert!(model_input.contains(message));
    }
    let pre_serialized = serde_json::to_string(&pre_failed).expect("transition serializes");
    assert!(!pre_serialized.contains("runtime_builtin_tool_call"));
    let post_serialized = serde_json::to_string(&post_failed).expect("transition serializes");
    assert!(!post_serialized.contains("raw result must stay private"));
}

/// Puts a field a newer build wrote on the direct call's saved execution object, which is at
/// `stage`, and one on its call object.
fn with_fields_on_direct_stage_and_call(checkpoint: &mut Value, stage: &str) {
    let execution = &mut checkpoint["turn"]["phase"]["batch"]["executions"][0];
    assert_eq!(execution["type"], stage);
    execution["saved_by_newer_build"] = json!(1);
    execution["call"]["call_saved_by_newer_build"] = json!(2);
}

/// Asserts that the direct call's next stage `stage`, a new object, does not carry the field of
/// the stage that ended, and that the call, the same object, keeps its own.
fn assert_direct_stage_left_and_call_kept(session: &HarnessSession, stage: &str) {
    let next = checkpoint_value(session);
    crate::core::Checkpoint::load(&next.to_string()).expect("the next checkpoint loads");
    let execution = &next["turn"]["phase"]["batch"]["executions"][0];
    assert_eq!(execution["type"], stage);
    assert_eq!(execution["saved_by_newer_build"], Value::Null);
    assert_eq!(execution["call"]["call_saved_by_newer_build"], json!(2));
}

///
/// *Prepare*: A direct call waiting on its pre-tool hook, restored from a checkpoint whose
/// execution object and call object each hold a field a newer build wrote; once with a policy
/// that lets the tool run, once with one that asks for an approval.
/// *Do*: The hook lets the call go on, so the call moves to its pending or its approval stage.
/// *Assert*: The next checkpoint loads; the new stage does not carry the field of the stage that
/// ended, and the call, the same object, keeps its own (ADR 0044 rule 7).
///
#[test]
fn a_direct_call_past_its_pre_hook_keeps_its_call_fields_and_leaves_those_of_the_stage_that_ended()
{
    let asking = {
        let mut config = serde_json::to_value(config_with_direct_tool_hooks()).unwrap();
        config["settings"]["tools"]["permissions"] = json!({
            "rules": [{
                "tools": ["file_system.read_file"],
                "decision": "ask",
                "allowlist": [],
                "denylist": [],
                "sensitive": [],
            }],
            "default": "allow",
        });
        serde_json::from_value::<HarnessConfig>(config).expect("permission policy is valid")
    };
    for (config, next_stage) in [
        (config_with_direct_tool_hooks(), "direct_pending"),
        (asking, "direct_awaiting_approval"),
    ] {
        // Prepare
        let (session, hook_action_id) =
            pending_direct_pre_hook(config.clone(), "turn-direct-stage", "call-direct-stage");
        let mut saved = checkpoint_value(&session);
        with_fields_on_direct_stage_and_call(&mut saved, "direct_awaiting_pre_hook");
        let checkpoint =
            crate::core::Checkpoint::load(&saved.to_string()).expect("checkpoint loads");
        let mut restored =
            HarnessSession::restore(config, checkpoint, 0).expect("checkpoint restores");

        // Do
        accepted_value(restored.apply(input(
            1,
            json!({
                "type": "hook_completed",
                "action_id": hook_action_id,
                "result": {
                    "hook": "pre_tool_call",
                    "output": {"type": "continue", "effective_arguments": {"path": "original.txt"}},
                },
            }),
        )));

        // Assert
        assert_direct_stage_left_and_call_kept(&restored, next_stage);
    }
}

///
/// *Prepare*: A direct call sent to the Runtime, restored from a checkpoint whose execution
/// object and call object each hold a field a newer build wrote.
/// *Do*: The tool succeeds, so the call moves to its post-tool hook stage.
/// *Assert*: The next checkpoint loads; the post-hook stage does not carry the field of the
/// stage that ended, and the call, the same object, keeps its own (ADR 0044 rule 7).
///
#[test]
fn a_direct_call_past_its_tool_run_keeps_its_call_fields_and_leaves_those_of_the_stage_that_ended()
{
    // Prepare
    let config = config_with_direct_tool_hooks();
    let call_id = "call-direct-post-stage";
    let (mut session, hook_action_id) =
        pending_direct_pre_hook(config.clone(), "turn-direct-post-stage", call_id);
    let sent = accepted_value(session.apply(input(
        3,
        json!({
            "type": "hook_completed",
            "action_id": hook_action_id,
            "result": {
                "hook": "pre_tool_call",
                "output": {"type": "continue", "effective_arguments": {"path": "original.txt"}},
            },
        }),
    )));
    let tool_action_id = dispatched_action_id(&sent).to_string();
    let mut saved = checkpoint_value(&session);
    with_fields_on_direct_stage_and_call(&mut saved, "direct_pending");
    let checkpoint = crate::core::Checkpoint::load(&saved.to_string()).expect("checkpoint loads");
    let mut restored = HarnessSession::restore(config, checkpoint, 0).expect("checkpoint restores");

    // Do
    accepted_value(restored.apply(input(
        1,
        tool_succeeded(&tool_action_id, call_id, "file text"),
    )));

    // Assert
    assert_direct_stage_left_and_call_kept(&restored, "direct_awaiting_post_hook");
}
