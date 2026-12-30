use super::*;
use crate::core::ManualClock;
use crate::core::ProgrammaticToolSettings;

fn run_typescript_completions(action_id: &str, calls: &[(&str, &str)]) -> Value {
    json!({
        "type": "completion_succeeded",
        "action_id": action_id,
        "result": {
            "parts": calls
                .iter()
                .map(|(call_id, source)| json!({
                    "type": "tool_call",
                    "id": call_id,
                    "name": "run_typescript",
                    "arguments_json": json!({"code": source}).to_string(),
                }))
                .collect::<Vec<_>>(),
            "finish_reason": "tool_call",
            "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
        },
    })
}

fn program_committed(turn_id: &str, action_id: &str, call_id: &str, source: &str) -> Value {
    let raw = json!({"code": source}).to_string();
    json!({
        "type": "assistant_message_committed",
        "turn_id": turn_id,
        "action_id": action_id,
        "candidate": {
            "message": {"role": "assistant", "content": [{
                "type": "tool_call", "id": call_id, "name": "run_typescript",
                "arguments": {"type": "json", "raw": raw, "value": {"code": source}},
            }]},
            "finish_reason": "tool_call",
            "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
        },
    })
}

fn programmatic_read_result(action: &Value, content: &str) -> Value {
    let path = action["call"]["arguments"]["path"]
        .as_str()
        .expect("filesystem action has a path");
    json!({
        "type": "tool_succeeded",
        "action_id": action["action_id"],
        "call_id": action["call_id"],
        "result": {
            "type": "success",
            "content": [],
            "structured_content": {
                "path": path,
                "content": content,
                "file_size_bytes": content.len(),
                "returned_bytes": content.len(),
                "offset": 0,
                "lines_read": 1,
                "was_truncated": false,
            }
        }
    })
}

fn action_without_model_input(action: &Value) -> Value {
    let mut semantic_action = action.clone();
    semantic_action
        .as_object_mut()
        .expect("action is an object")
        .remove("model_input");
    semantic_action
}

fn contains_text(messages: &[Value], expected: &str) -> bool {
    messages.iter().any(|message| {
        message["content"]
            .as_array()
            .is_some_and(|content| content.iter().any(|block| block["text"] == expected))
    })
}

fn next_llm_call_directive(result: &Value) -> &Value {
    result["transition"]["next"]["directives"]
        .as_array()
        .expect("next directives are an array")
        .iter()
        .find(|directive| directive["action"]["type"] == "llm_call")
        .expect("transition contains an llm_call directive")
}

fn next_model_messages(result: &Value) -> &[Value] {
    next_llm_call_directive(result)["action"]["model_input"]["messages"]["messages"]
        .as_array()
        .expect("llm_call carries model messages")
}

fn parent_tool_message<'a>(result: &'a Value, tool_call_id: &str) -> &'a Value {
    next_model_messages(result)
        .iter()
        .find(|message| message["role"] == "tool" && message["tool_call_id"] == tool_call_id)
        .expect("llm_call carries the parent program result")
}

///
/// *Prepare*: A fresh session exposes its initial model tool catalog.
/// *Do*: Call `tools.self.sleep` from `run_typescript`, then return its Runtime result.
/// *Assert*: Sleep is absent from the direct catalog, dispatches as `self.sleep`, and resumes model execution.
///
#[test]
fn self_sleep_is_programmatic_only_and_uses_the_runtime_route() {
    // Prepare
    let mut session = HarnessSession::create(config()).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-self-sleep", "wait briefly", "queue"),
    )));
    let completion_action = &started["transition"]["next"]["directives"][0]["action"];
    let completion_action_id = completion_action["action_id"]
        .as_str()
        .expect("turn dispatches a completion")
        .to_string();
    let top_level_tools = completion_action["model_input"]["tool_catalog"]["tools"]
        .as_array()
        .expect("initial tool catalog is an array");

    // Do
    let pending = accepted_value(session.apply(input(
        2,
        run_typescript_completions(
            &completion_action_id,
            &[(
                "program-self-sleep",
                "async function main() { return tools.self.sleep({ seconds: 0.25 }); }",
            )],
        ),
    )));
    let action = &pending["transition"]["next"]["directives"][0]["action"];
    let resumed = accepted_value(session.apply(input(
        3,
        json!({
            "type": "tool_succeeded",
            "action_id": action["action_id"],
            "call_id": action["call_id"],
            "result": {
                "type": "success",
                "content": [],
                "structured_content": {"seconds": 0.25},
            },
        }),
    )));

    // Assert
    assert!(
        top_level_tools
            .iter()
            .all(|tool| tool["name"] != "sleep" && tool["name"] != "self.sleep")
    );
    assert_eq!(action["type"], "runtime_builtin_tool_call");
    assert_eq!(action["call"]["name"], "self.sleep");
    assert_eq!(action["call"]["arguments"], json!({"seconds": 0.25}));
    assert_eq!(
        resumed["transition"]["next"]["directives"][0]["action"]["type"],
        "llm_call"
    );
}

///
/// *Prepare*: A programmatic filesystem read is stopped by a pre-tool hook before any Runtime tool action is dispatched.
/// *Do*: Complete the hook with a skip reason that has model-visible and user-only text through the serialized Core interface.
/// *Assert*: Core commits one skipped external result, resumes the private program, and asks the model to continue with the visible reason, without the user-only text and without dispatching the filesystem call.
///
#[test]
fn programmatic_pre_tool_skip_commits_the_normalized_result() {
    // Prepare
    let mut config = config();
    crate::core::testing::add_always_hook(&mut config, HookPoint::PreToolCall);
    let mut session = HarnessSession::create(config).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-program-pre-skip", "read the protected file", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let source =
        "async function main() { return tools.file_system.read_file({ path: 'protected.txt' }); }";
    let hook_pending = accepted_value(session.apply(input(
        2,
        run_typescript_completions(&completion_action_id, &[("program-pre-skip", source)]),
    )));
    let hook_action = &hook_pending["transition"]["next"]["directives"][0]["action"];
    let hook_action_id = hook_action["action_id"]
        .as_str()
        .expect("pre-tool hook has an action ID")
        .to_string();
    let tool_action_id = hook_action["input"]["tool_call"]["action_id"].clone();
    let tool_call_id = hook_action["input"]["tool_call"]["call_id"].clone();

    let reason = json!([
        {"type": "text", "text": "workspace policy denied the read"},
        {
            "type": "text",
            "text": "operator note: the file holds credentials",
            "annotations": {"audience": ["user"]},
        },
    ]);

    // Do
    let skipped = accepted_value(session.apply(input(
        3,
        json!({
            "type": "hook_completed",
            "action_id": hook_action_id,
            "result": {
                "hook": "pre_tool_call",
                "output": {
                    "type": "skip",
                    "reason": reason.clone(),
                },
            },
        }),
    )));

    // Assert
    assert_eq!(hook_action["hook"], "pre_tool_call");
    let observations = skipped["transition"]["observations"]
        .as_array()
        .expect("observations are an array");
    assert_eq!(observations.len(), 2);
    assert_eq!(observations[0]["type"], "tool_result_committed");
    assert_eq!(observations[0]["action_id"], tool_action_id);
    assert_eq!(observations[0]["call_id"], tool_call_id);
    assert!(observations[0].get("duration_ms").is_none());
    assert_eq!(
        observations[0]["call"],
        hook_action["input"]["tool_call"]["call"]
    );
    assert_eq!(observations[0]["result"]["type"], "failure");
    assert_eq!(observations[0]["result"]["error"]["code"], "tool_skipped");
    assert_eq!(observations[0]["result"]["content"], reason);
    assert_eq!(
        observations[0]["result"]["error"]["message"],
        "workspace policy denied the read"
    );
    assert_eq!(observations[1]["type"], "tool_execution_finished");
    assert_eq!(observations[1]["call_id"], "program-pre-skip");
    assert_eq!(observations[1]["result"]["type"], "failure");
    assert_eq!(observations[1]["result"]["error"]["code"], "tool_skipped");
    let directives = skipped["transition"]["next"]["directives"]
        .as_array()
        .expect("next directives are an array");
    assert!(
        directives
            .iter()
            .any(|directive| directive["action"]["type"] == "llm_call")
    );
    assert!(
        directives
            .iter()
            .all(|directive| directive["action"]["type"] != "runtime_builtin_tool_call")
    );
    let program_result = parent_tool_message(&skipped, "program-pre-skip");
    assert_eq!(program_result["outcome"], "failure");
    let program_text = program_result["content"][0]["text"]
        .as_str()
        .expect("the program result is text");
    assert!(
        program_text.contains(r#""message":"workspace policy denied the read""#),
        "the model sees the hook's skip reason: {program_text}"
    );
    assert!(
        !program_text.contains("operator note"),
        "the model does not see user-only reason text: {program_text}"
    );
}

///
/// *Prepare*: A programmatic filesystem read is stopped by a pre-tool hook before any Runtime tool action is dispatched.
/// *Do*: Complete the hook with a skip reason that has only user-only text through the serialized Core interface.
/// *Assert*: The skipped result keeps the reason as its content, its error message stays the generic one, and the model sees that message without the user-only text.
///
#[test]
fn programmatic_pre_tool_skip_without_visible_reason_keeps_the_generic_message() {
    // Prepare
    let mut config = config();
    crate::core::testing::add_always_hook(&mut config, HookPoint::PreToolCall);
    let mut session = HarnessSession::create(config).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message(
            "turn-program-hidden-skip",
            "read the protected file",
            "queue",
        ),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let source =
        "async function main() { return tools.file_system.read_file({ path: 'protected.txt' }); }";
    let hook_pending = accepted_value(session.apply(input(
        2,
        run_typescript_completions(&completion_action_id, &[("program-hidden-skip", source)]),
    )));
    let hook_action_id = hook_pending["transition"]["next"]["directives"][0]["action"]["action_id"]
        .as_str()
        .expect("pre-tool hook has an action ID")
        .to_string();
    let reason = json!([
        {
            "type": "text",
            "text": "operator note: the file holds credentials",
            "annotations": {"audience": ["user"]},
        },
    ]);

    // Do
    let skipped = accepted_value(session.apply(input(
        3,
        json!({
            "type": "hook_completed",
            "action_id": hook_action_id,
            "result": {
                "hook": "pre_tool_call",
                "output": {
                    "type": "skip",
                    "reason": reason.clone(),
                },
            },
        }),
    )));

    // Assert
    let observations = skipped["transition"]["observations"]
        .as_array()
        .expect("observations are an array");
    assert_eq!(observations[0]["type"], "tool_result_committed");
    assert!(observations[0].get("duration_ms").is_none());
    assert_eq!(observations[0]["result"]["error"]["code"], "tool_skipped");
    assert_eq!(observations[0]["result"]["content"], reason);
    assert_eq!(
        observations[0]["result"]["error"]["message"],
        "Tool execution was skipped by Runtime policy."
    );
    let program_text = parent_tool_message(&skipped, "program-hidden-skip")["content"][0]["text"]
        .as_str()
        .expect("the program result is text")
        .to_string();
    assert!(
        program_text.contains(r#""message":"Tool execution was skipped by Runtime policy.""#),
        "the model sees the generic skip message: {program_text}"
    );
    assert!(
        !program_text.contains("operator note"),
        "the model does not see user-only reason text: {program_text}"
    );
}

///
/// *Prepare*: A programmatic provided tool is checkpointed while its pre-tool hook is pending.
/// *Do*: Restore the session and continue the hook with arguments that violate its configured schema.
/// *Assert*: The restored catalog finds the rewrite invalid: Core warns, and the program reads the failure instead of a tool result.
///
#[test]
fn restored_programmatic_provided_tool_hook_arguments_use_its_resolved_input_schema() {
    // Prepare
    let mut config = config();
    crate::core::testing::add_always_hook(&mut config, HookPoint::PreToolCall);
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
            "exposure": "programmatic",
        }],
    }]))
    .expect("provided tool configuration is valid");
    let mut session = HarnessSession::create(config.clone()).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message(
            "turn-restored-provided-hook",
            "find the planning event",
            "queue",
        ),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let source =
        "async function main() { return tools.calendar.find_event({ query: 'planning' }); }";
    let hook_pending = accepted_value(session.apply(input(
        2,
        run_typescript_completions(
            &completion_action_id,
            &[("program-restored-provided-hook", source)],
        ),
    )));
    let hook_action_id = dispatched_action_id(&hook_pending).to_string();
    let checkpoint = session
        .checkpoint()
        .expect("pending provided-tool hook checkpoints");
    let encoded = serde_json::to_string(&checkpoint).expect("checkpoint serializes");
    let decoded = Checkpoint::load(&encoded).expect("checkpoint decodes");
    let mut restored =
        HarnessSession::restore(config, decoded, 0).expect("provided-tool hook restores");

    // Do
    let failed = accepted_value(restored.apply(input(
        1,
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
    let message = "A pre_tool_call hook returned arguments for `calendar.find_event` that do \
                   not satisfy its input schema: the array value is not of type \"object\". The tool did not run.";
    let observations = failed["transition"]["observations"]
        .as_array()
        .expect("observations are an array");
    assert_eq!(observations.len(), 3);
    assert_eq!(observations[0]["type"], "warning");
    assert_eq!(observations[0]["code"], "pre_tool_call_arguments_invalid");
    assert_eq!(observations[0]["message"], message);
    assert_eq!(
        observations[0]["details"]["hook_binding_ids"],
        json!(["test-hook-0-PreToolCall"])
    );
    assert_eq!(observations[1]["type"], "tool_result_committed");
    assert_eq!(
        observations[1]["call"]["arguments"],
        json!({"query": "planning"})
    );
    assert_eq!(
        observations[1]["result"]["error"]["code"],
        "pre_tool_call_arguments_invalid"
    );
    assert_eq!(observations[2]["type"], "tool_execution_finished");
    assert_eq!(observations[2]["call_id"], "program-restored-provided-hook");
    let program_result = observations[2]["result"]["content"][0]["text"]
        .as_str()
        .expect("the program result is text");
    assert!(program_result.contains("\"code\":\"pre_tool_call_arguments_invalid\""));
    assert_eq!(
        failed["transition"]["next"]["directives"][0]["action"]["type"],
        "llm_call"
    );
}

///
/// *Prepare*: A programmatic filesystem result is waiting for a post-tool hook, so the raw result is not yet committed.
/// *Do*: Fail the pending hook through the serialized Core interface.
/// *Assert*: Core commits the hook failure for the external operation, resumes the private program with that failure, and never commits the raw result.
///
#[test]
fn programmatic_post_tool_failure_commits_only_the_hook_failure() {
    // Prepare
    let mut config = config();
    crate::core::testing::add_always_hook(&mut config, HookPoint::PostToolCall);
    let mut session = HarnessSession::create(config).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-program-post-failure", "read the report", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let source =
        "async function main() { return tools.file_system.read_file({ path: 'report.txt' }); }";
    let tool_pending = accepted_value(session.apply(input(
        2,
        run_typescript_completions(&completion_action_id, &[("program-post-failure", source)]),
    )));
    let tool_action = tool_pending["transition"]["next"]["directives"][0]["action"].clone();
    let hook_pending = accepted_value(session.apply(input(
        3,
        programmatic_read_result(&tool_action, "raw report"),
    )));
    let hook_action = &hook_pending["transition"]["next"]["directives"][0]["action"];
    let hook_action_id = hook_action["action_id"]
        .as_str()
        .expect("post-tool hook has an action ID")
        .to_string();

    // Do
    let failed = accepted_value(session.apply(input(
        4,
        json!({
            "type": "hook_failed",
            "action_id": hook_action_id,
            "error": {
                "code": "hook_timeout",
                "message": "post-tool policy timed out",
                "retryable": false,
                "details": {"hook": "post_tool_call"},
            },
        }),
    )));

    // Assert
    assert_eq!(hook_pending["transition"]["observations"], json!([]));
    assert_eq!(hook_action["hook"], "post_tool_call");
    let observations = failed["transition"]["observations"]
        .as_array()
        .expect("observations are an array");
    assert_eq!(observations.len(), 2);
    assert_eq!(observations[0]["type"], "tool_result_committed");
    assert_eq!(observations[0]["action_id"], tool_action["action_id"]);
    assert_eq!(observations[0]["call_id"], tool_action["call_id"]);
    assert_eq!(observations[0]["duration_ms"], 1);
    assert_eq!(observations[0]["result"]["type"], "failure");
    assert_eq!(observations[0]["result"]["error"]["code"], "hook_timeout");
    assert_eq!(
        observations[0]["result"]["content"],
        json!([{"type": "text", "text": "post-tool policy timed out"}])
    );
    assert_eq!(observations[1]["type"], "tool_execution_finished");
    assert_eq!(observations[1]["call_id"], "program-post-failure");
    assert_eq!(observations[1]["result"]["type"], "failure");
    assert_eq!(observations[1]["result"]["error"]["code"], "hook_timeout");
    assert_eq!(
        failed["transition"]["next"]["directives"][0]["action"]["type"],
        "llm_call"
    );
    assert_eq!(
        parent_tool_message(&failed, "program-post-failure")["outcome"],
        "failure"
    );
}

///
/// *Prepare*: A turn's `run_typescript` completion dispatches two parallel filesystem reads, which remain pending at an opaque checkpoint.
/// *Do*: Restore the checkpoint and return the second read before the first to both the live and restored sessions.
/// *Assert*: The program candidate commits before ordinary filesystem effects, both continuations and checkpoints agree, and the completed program result reaches model input despite append-versus-replace delivery.
///
#[test]
fn parallel_programmatic_tools_survive_checkpoint_restore() {
    // Prepare
    let config = config();
    let mut uninterrupted = HarnessSession::create(config.clone()).expect("session creates");
    let started = accepted_value(uninterrupted.apply(input(
        1,
        user_message("turn-program", "read both files", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let source = "async function main() { const [first, second] = await Promise.all([tools.file_system.read_file({ path: 'first.txt' }), tools.file_system.read_file({ path: 'second.txt' })]); return { first: first.content, second: second.content }; }";
    let program_started = accepted_value(uninterrupted.apply(input(
        2,
        json!({
            "type": "completion_succeeded",
            "action_id": completion_action_id,
            "result": {
                "parts": [{
                    "type": "tool_call",
                    "id": "program-call",
                    "name": "run_typescript",
                    "arguments_json": json!({"code": source}).to_string(),
                }],
                "finish_reason": "tool_call",
                "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
            }
        }),
    )));
    let tool_actions: [Value; 2] = program_started["transition"]["next"]["directives"]
        .as_array()
        .expect("parallel reads produce action directives")
        .iter()
        .map(|directive| directive["action"].clone())
        .collect::<Vec<_>>()
        .try_into()
        .expect("parallel reads dispatch exactly two actions");
    let [first_action, second_action] = tool_actions;
    let pending_inspection = inspection_value(&uninterrupted);
    let pending_checkpoint_value = checkpoint_value(&uninterrupted);
    let pending_checkpoint = uninterrupted
        .checkpoint()
        .expect("pending program checkpoint captures");
    let encoded = serde_json::to_string(&pending_checkpoint).expect("checkpoint serializes");
    let decoded = Checkpoint::load(&encoded).expect("checkpoint decodes");
    let mut restored =
        HarnessSession::restore(config, decoded, 0).expect("pending program checkpoint restores");
    let restored_pending_inspection = inspection_value(&restored);
    let restored_pending_checkpoint = checkpoint_value(&restored);
    let second_result = programmatic_read_result(&second_action, "second");
    let first_result = programmatic_read_result(&first_action, "first");

    // Do
    let uninterrupted_second = accepted_value(uninterrupted.apply(input(3, second_result.clone())));
    let restored_second = accepted_value(restored.apply(input_at(1, 3, second_result)));
    let uninterrupted_checkpoint_after_second = checkpoint_value(&uninterrupted);
    let restored_checkpoint_after_second = checkpoint_value(&restored);
    let uninterrupted_completed =
        accepted_value(uninterrupted.apply(input(4, first_result.clone())));
    let restored_completed = accepted_value(restored.apply(input_at(2, 4, first_result)));

    // Assert
    assert_eq!(
        program_started["transition"]["observations"],
        json!([program_committed("turn-program", &completion_action_id, "program-call", source), {
            "type": "tool_execution_started",
            "turn_id": "turn-program",
            "call_id": "program-call",
            "executed_by_core": true,
        }])
    );
    assert_eq!(first_action["type"], "runtime_builtin_tool_call");
    assert_eq!(first_action["call"]["name"], "file_system.read_file");
    assert_eq!(first_action["call"]["arguments"]["path"], "first.txt");
    assert_eq!(second_action["type"], "runtime_builtin_tool_call");
    assert_eq!(second_action["call"]["name"], "file_system.read_file");
    assert_eq!(second_action["call"]["arguments"]["path"], "second.txt");
    assert!(
        !serde_json::to_string(&program_started["transition"]["next"])
            .expect("actions serialize")
            .contains("run_typescript")
    );
    assert_eq!(
        pending_inspection["pending_actions"],
        json!([
            {
                "type": "runtime_builtin_tool_call",
                "action_id": first_action["action_id"],
                "call_id": first_action["call_id"],
                "name": "file_system.read_file",
            },
            {
                "type": "runtime_builtin_tool_call",
                "action_id": second_action["action_id"],
                "call_id": second_action["call_id"],
                "name": "file_system.read_file",
            }
        ])
    );
    assert_eq!(
        restored_pending_inspection["pending_actions"],
        pending_inspection["pending_actions"]
    );
    assert_eq!(restored_pending_checkpoint, pending_checkpoint_value);
    assert_eq!(
        uninterrupted_second["transition"]["observations"],
        restored_second["transition"]["observations"]
    );
    assert_eq!(
        uninterrupted_second["transition"]["observations"][0]["type"],
        "tool_result_committed"
    );
    assert_eq!(
        uninterrupted_second["transition"]["observations"][0]["action_id"],
        second_action["action_id"]
    );
    assert!(
        !serde_json::to_string(&uninterrupted_second["transition"]["observations"])
            .expect("observations serialize")
            .contains("run_typescript")
    );
    assert_eq!(
        uninterrupted_checkpoint_after_second,
        restored_checkpoint_after_second
    );
    assert_eq!(
        uninterrupted_completed["transition"]["observations"],
        restored_completed["transition"]["observations"]
    );
    assert_eq!(
        uninterrupted_completed["transition"]["observations"][0]["type"],
        "tool_result_committed"
    );
    assert_eq!(
        uninterrupted_completed["transition"]["observations"][0]["action_id"],
        first_action["action_id"]
    );
    assert_eq!(
        uninterrupted_completed["transition"]["observations"][1]["type"],
        "tool_execution_finished"
    );
    assert_eq!(
        uninterrupted_completed["transition"]["observations"][1]["call_id"],
        "program-call"
    );
    assert_eq!(
        uninterrupted_completed["transition"]["turn"],
        restored_completed["transition"]["turn"]
    );
    assert_eq!(
        checkpoint_value(&uninterrupted),
        checkpoint_value(&restored)
    );

    let uninterrupted_directive = &uninterrupted_completed["transition"]["next"]["directives"][0];
    let restored_directive = &restored_completed["transition"]["next"]["directives"][0];
    let uninterrupted_action = &uninterrupted_directive["action"];
    let restored_action = &restored_directive["action"];
    assert_eq!(uninterrupted_directive["type"], restored_directive["type"]);
    assert_eq!(
        action_without_model_input(uninterrupted_action),
        action_without_model_input(restored_action)
    );
    assert_eq!(uninterrupted_action["type"], "llm_call");
    assert_eq!(
        uninterrupted_action["model_input"]["messages"]["type"],
        "append"
    );
    assert_eq!(
        restored_action["model_input"]["messages"]["type"],
        "replace"
    );
    assert_eq!(
        uninterrupted_action["model_input"]["tool_catalog"]["type"],
        "keep"
    );
    assert_eq!(
        restored_action["model_input"]["tool_catalog"]["type"],
        "replace"
    );
    assert_eq!(
        uninterrupted_action["model_input"]["tool_catalog"]["revision"],
        restored_action["model_input"]["tool_catalog"]["revision"]
    );
    assert_eq!(
        restored_action["model_input"]["tool_catalog"]["tools"],
        started["transition"]["next"]["directives"][0]["action"]["model_input"]["tool_catalog"]["tools"]
    );
    let uninterrupted_messages = uninterrupted_action["model_input"]["messages"]["messages"]
        .as_array()
        .expect("live completion appends model messages");
    let restored_messages = restored_action["model_input"]["messages"]["messages"]
        .as_array()
        .expect("restored completion replaces model messages");
    assert_eq!(
        &restored_messages[restored_messages.len() - uninterrupted_messages.len()..],
        uninterrupted_messages
    );
    assert!(contains_text(
        uninterrupted_messages,
        r#"{"first":"first","second":"second"}"#
    ));
}

///
/// *Prepare*: A program reads one file, derives the path for a second read, and checkpoints while the first read is pending.
/// *Do*: Restore the checkpoint, return the first result to both sessions, then return the newly dispatched second result.
/// *Assert*: Replay emits the same second action and both sessions finish with identical program output and checkpoints.
///
#[test]
fn sequential_programmatic_rounds_survive_checkpoint_restore() {
    // Prepare
    let config = config();
    let mut live = HarnessSession::create(config.clone()).expect("session creates");
    let started = accepted_value(live.apply(input(
        1,
        user_message("turn-sequential-program", "read the derived file", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let source = "async function main() { const first = await tools.file_system.read_file({ path: 'first.txt' }); const second = await tools.file_system.read_file({ path: first.content }); return { final: second.content }; }";
    let first_pending = accepted_value(live.apply(input(
        2,
        run_typescript_completions(&completion_action_id, &[("sequential-program", source)]),
    )));
    let first_action = first_pending["transition"]["next"]["directives"][0]["action"].clone();
    let checkpoint = live.checkpoint().expect("checkpoint captures");
    let encoded = serde_json::to_string(&checkpoint).expect("checkpoint serializes");
    let decoded = Checkpoint::load(&encoded).expect("checkpoint decodes");
    let mut restored = HarnessSession::restore(config, decoded, 0).expect("checkpoint restores");
    let first_result = programmatic_read_result(&first_action, "second.txt");

    // Do
    let live_second = accepted_value(live.apply(input(3, first_result.clone())));
    let restored_second = accepted_value(restored.apply(input(1, first_result)));
    let live_second_action = live_second["transition"]["next"]["directives"][0]["action"].clone();
    let restored_second_action =
        restored_second["transition"]["next"]["directives"][0]["action"].clone();
    let second_result = programmatic_read_result(&live_second_action, "final contents");
    let live_completed = accepted_value(live.apply(input(4, second_result.clone())));
    let restored_completed = accepted_value(restored.apply(input(2, second_result)));

    // Assert
    assert_eq!(first_action["call"]["arguments"]["path"], "first.txt");
    assert_eq!(live_second_action, restored_second_action);
    assert_eq!(
        live_second_action["call"]["arguments"]["path"],
        "second.txt"
    );
    assert_ne!(live_second_action["action_id"], first_action["action_id"]);
    assert_eq!(checkpoint_value(&live), checkpoint_value(&restored));
    assert_eq!(
        live_completed["transition"]["observations"],
        restored_completed["transition"]["observations"]
    );
    let live_parent_result = parent_tool_message(&live_completed, "sequential-program");
    let restored_parent_result = parent_tool_message(&restored_completed, "sequential-program");
    assert_eq!(live_parent_result, restored_parent_result);
    assert_eq!(live_parent_result["outcome"], "success");
    assert_eq!(
        live_parent_result["content"],
        json!([{"type": "text", "text": "{\"final\":\"final contents\"}"}])
    );
}

///
/// *Prepare*: One assistant completion contains two independent parent `run_typescript` calls, each dispatching one filesystem read.
/// *Do*: Return the second nested result before the first.
/// *Assert*: Execution frames remain separate and final parent tool messages preserve each program's own label and result.
///
#[test]
fn multiple_parent_programs_keep_independent_execution_frames() {
    // Prepare
    let mut session = HarnessSession::create(config()).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-multiple-programs", "run both programs", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let first_source = "async function main() { const result = await tools.file_system.read_file({ path: 'first.txt' }); return { label: 'first', content: result.content }; }";
    let second_source = "async function main() { const result = await tools.file_system.read_file({ path: 'second.txt' }); return { label: 'second', content: result.content }; }";
    let pending = accepted_value(session.apply(input(
        2,
        run_typescript_completions(
            &completion_action_id,
            &[
                ("parent-program-first", first_source),
                ("parent-program-second", second_source),
            ],
        ),
    )));
    let actions = pending["transition"]["next"]["directives"]
        .as_array()
        .expect("programs dispatch actions")
        .iter()
        .map(|directive| directive["action"].clone())
        .collect::<Vec<_>>();
    let first_action = actions
        .iter()
        .find(|action| action["call"]["arguments"]["path"] == "first.txt")
        .expect("first program dispatches")
        .clone();
    let second_action = actions
        .iter()
        .find(|action| action["call"]["arguments"]["path"] == "second.txt")
        .expect("second program dispatches")
        .clone();

    // Do
    let second_committed = accepted_value(session.apply(input(
        3,
        programmatic_read_result(&second_action, "second contents"),
    )));
    let completed = accepted_value(session.apply(input(
        4,
        programmatic_read_result(&first_action, "first contents"),
    )));

    // Assert
    assert_ne!(first_action["action_id"], second_action["action_id"]);
    assert_eq!(second_committed["transition"]["next"]["type"], "actions");
    assert_eq!(
        second_committed["transition"]["next"]["directives"][0]["type"],
        "keep"
    );
    let first_action_keep = second_committed["transition"]["next"]["directives"]
        .as_array()
        .expect("next directives are an array")
        .iter()
        .find(|directive| {
            directive["type"] == "keep" && directive["action_id"] == first_action["action_id"]
        })
        .expect("the first nested action remains pending");
    assert_eq!(first_action_keep["action_id"], first_action["action_id"]);
    assert_eq!(
        inspection_value(&session)["pending_actions"][0]["type"],
        "completion"
    );
    let first_result = parent_tool_message(&completed, "parent-program-first");
    let second_result = parent_tool_message(&completed, "parent-program-second");
    assert_eq!(first_result["outcome"], "success");
    assert_eq!(second_result["outcome"], "success");
    assert_eq!(
        first_result["content"],
        json!([{
            "type": "text",
            "text": "{\"label\":\"first\",\"content\":\"first contents\"}"
        }])
    );
    assert_eq!(
        second_result["content"],
        json!([{
            "type": "text",
            "text": "{\"label\":\"second\",\"content\":\"second contents\"}"
        }])
    );
    assert!(
        !serde_json::to_string(&completed["transition"]["observations"])
            .expect("observations serialize")
            .contains("run_typescript")
    );
}

///
/// *Prepare*: Two fresh sessions run TypeScript that either returns locally or throws before requesting any external operation.
/// *Do*: Apply each model completion through the serialized Core interface.
/// *Assert*: Both outcomes remain inside Core, return control to the model, and expose only the private tool result in model context.
///
#[test]
fn local_program_success_and_failure_stay_inside_core() {
    // Prepare
    let cases = [
        (
            "turn-local-success",
            "local-success",
            "async function main() { return { value: 42 }; }",
            "success",
        ),
        (
            "turn-local-failure",
            "local-failure",
            "async function main() { throw new Error('local boom'); }",
            "failure",
        ),
    ];

    for (turn_id, call_id, source, expected_outcome) in cases {
        let mut session = HarnessSession::create(config()).expect("session creates");
        let started = accepted_value(
            session.apply(input(1, user_message(turn_id, "run local code", "queue"))),
        );
        let completion_action_id = dispatched_action_id(&started).to_string();

        // Do
        let result = accepted_value(session.apply(input(
            2,
            run_typescript_completions(&completion_action_id, &[(call_id, source)]),
        )));

        // Assert
        let directives = result["transition"]["next"]["directives"]
            .as_array()
            .expect("local program returns one completion directive");
        assert_eq!(directives[0]["action"]["type"], "llm_call");
        assert!(
            directives
                .iter()
                .all(|directive| directive["action"]["type"] != "runtime_builtin_tool_call")
        );
        let parent_result = parent_tool_message(&result, call_id);
        assert_eq!(parent_result["outcome"], expected_outcome);
        let result_text = parent_result["content"][0]["text"]
            .as_str()
            .expect("parent program result starts with text");
        if expected_outcome == "success" {
            assert_eq!(
                parent_result["content"],
                json!([{
                    "type": "text",
                    "text": "{\"value\":42}"
                }])
            );
        } else {
            assert!(result_text.contains("run_typescript failed"));
            assert!(result_text.contains("local boom"));
        }
        assert_eq!(
            result["transition"]["observations"][0],
            program_committed(turn_id, &completion_action_id, call_id, source),
        );
        assert_eq!(
            result["transition"]["observations"][1],
            json!({
                "type": "tool_execution_started",
                "turn_id": turn_id,
                "call_id": call_id,
                "executed_by_core": true,
            })
        );
        assert_eq!(
            result["transition"]["observations"][2]["type"],
            "tool_execution_finished"
        );
        assert_eq!(result["transition"]["observations"][2]["call_id"], call_id);
        assert_eq!(
            result["transition"]["observations"][2]["result"]["type"],
            expected_outcome
        );
    }
}

///
/// *Prepare*: A program awaits one filesystem read without catching failures.
/// *Do*: Return a failed Runtime tool result.
/// *Assert*: Core commits the ordinary external result, converts it into a private program failure, and asks the model to continue.
///
#[test]
fn uncaught_programmatic_tool_failure_returns_a_private_program_error() {
    // Prepare
    let mut session = HarnessSession::create(config()).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-program-failure", "read the missing file", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let source =
        "async function main() { return tools.file_system.read_file({ path: 'missing.txt' }); }";
    let pending = accepted_value(session.apply(input(
        2,
        run_typescript_completions(&completion_action_id, &[("program-failure", source)]),
    )));
    let action = &pending["transition"]["next"]["directives"][0]["action"];

    // Do
    let failed = accepted_value(session.apply(input(
        3,
        json!({
            "type": "tool_failed",
            "action_id": action["action_id"],
            "call_id": action["call_id"],
            "result": {
                "type": "failure",
                "content": [{"type": "text", "text": "missing file diagnostics"}],
                "structured_content": {"path": "missing.txt"},
                "error": {
                    "code": "not_found",
                    "message": "missing.txt was not found",
                    "retryable": false,
                    "details": {"path": "missing.txt"}
                }
            }
        }),
    )));

    // Assert
    assert_eq!(
        failed["transition"]["observations"][0]["type"],
        "tool_result_committed"
    );
    assert_eq!(
        failed["transition"]["observations"][0]["action_id"],
        action["action_id"]
    );
    assert_eq!(
        failed["transition"]["next"]["directives"][0]["action"]["type"],
        "llm_call"
    );
    let parent_result = parent_tool_message(&failed, "program-failure");
    assert_eq!(parent_result["outcome"], "failure");
    let parent_result_text = parent_result["content"][0]["text"]
        .as_str()
        .expect("failed parent program result starts with text");
    assert!(parent_result_text.contains("run_typescript failed"));
    assert!(parent_result_text.contains("missing.txt was not found"));
    assert_eq!(
        failed["transition"]["observations"][1]["type"],
        "tool_execution_finished"
    );
    assert_eq!(
        failed["transition"]["observations"][1]["call_id"],
        "program-failure"
    );
    assert_eq!(
        failed["transition"]["observations"][1]["result"]["type"],
        "failure"
    );
}

///
/// *Prepare*: A checkpointed program logs to stdout and stderr, then receives structured data, visible rich content, user-only content, and client metadata.
/// *Do*: Return the same nested result to the live and restored sessions.
/// *Assert*: Both model projections agree, preserve compact output and log order, retain only visible rich content, and strip client-only data.
///
#[test]
fn program_result_projection_is_safe_and_restore_stable() {
    // Prepare
    let config = config();
    let mut live = HarnessSession::create(config.clone()).expect("session creates");
    let started = accepted_value(live.apply(input(
        1,
        user_message("turn-program-projection", "summarize the report", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let source = "async function main() { console.log('program stdout'); console.error('program stderr'); const result = await tools.file_system.read_file({ path: 'report.txt' }); return { content: result.content }; }";
    let pending = accepted_value(live.apply(input(
        2,
        run_typescript_completions(&completion_action_id, &[("program-projection", source)]),
    )));
    let action = pending["transition"]["next"]["directives"][0]["action"].clone();
    let checkpoint = live.checkpoint().expect("checkpoint captures");
    let encoded = serde_json::to_string(&checkpoint).expect("checkpoint serializes");
    let decoded = Checkpoint::load(&encoded).expect("checkpoint decodes");
    let mut restored = HarnessSession::restore(config, decoded, 0).expect("checkpoint restores");
    let command = json!({
        "type": "tool_succeeded",
        "action_id": action["action_id"],
        "call_id": action["call_id"],
        "result": {
            "type": "success",
            "content": [
                {"type": "text", "text": "large intermediary text"},
                {
                    "type": "image",
                    "data": "visible-image",
                    "mimeType": "image/png",
                    "_meta": {"block": "client-visible-only"}
                },
                {
                    "type": "image",
                    "data": "hidden-image",
                    "mimeType": "image/png",
                    "annotations": {"audience": ["user"]},
                    "_meta": {"private": true}
                }
            ],
            "structured_content": {
                "path": "report.txt",
                "content": "summary",
                "file_size_bytes": 7,
                "returned_bytes": 7,
                "offset": 0,
                "lines_read": 1,
                "was_truncated": false
            },
            "_meta": {"request": "client-secret"}
        }
    });

    // Do
    let live_completed = accepted_value(live.apply(input(3, command.clone())));
    let restored_completed = accepted_value(restored.apply(input(1, command)));
    let live_tool_message = parent_tool_message(&live_completed, "program-projection");
    let restored_tool_message = parent_tool_message(&restored_completed, "program-projection");

    // Assert
    assert_eq!(live_tool_message, restored_tool_message);
    assert_eq!(live_tool_message["role"], "tool");
    assert_eq!(live_tool_message["outcome"], "success");
    assert_eq!(
        live_tool_message["content"],
        json!([
            {"type": "text", "text": "{\"content\":\"summary\"}"},
            {"type": "text", "text": "stdout:\nprogram stdout"},
            {"type": "text", "text": "stderr:\nprogram stderr"},
            {
                "type": "text",
                "text": "Additional content from `tools.file_system.read_file` (call 1):"
            },
            {"type": "image", "data": "visible-image", "mimeType": "image/png"}
        ])
    );
    let serialized = serde_json::to_string(live_tool_message).expect("tool message serializes");
    assert!(!serialized.contains("large intermediary text"));
    assert!(!serialized.contains("hidden-image"));
    assert!(!serialized.contains("client-visible-only"));
    assert!(!serialized.contains("client-secret"));
    assert_eq!(checkpoint_value(&live), checkpoint_value(&restored));
}

/// The `programmatic_read` action that reads `path`, in an accepted result.
fn read_action<'a>(result: &'a Value, path: &str) -> Option<&'a Value> {
    result["transition"]["next"]["directives"]
        .as_array()
        .expect("next directives are an array")
        .iter()
        .map(|directive| &directive["action"])
        .find(|action| action["call"]["arguments"]["path"] == path)
}

///
/// *Prepare*: A session under the 1 s round limit a Workflows host sets, on a manual clock, with
/// two programs of one completion waiting for file reads; the second reads another file once its
/// read returns.
/// *Do*: Apply the first read result, advance the clock past the limit, then apply the second one
/// either with the same determinism time (the same Host step) or with a later one.
/// *Assert*: In the same step, the second program finds the step's deadline passed: it ends at
/// once with the message that it had no time left, without the next read. In a later step it gets
/// a deadline of its own and asks for the next read.
///
#[rstest::rstest]
#[case::same_step(3, false)]
#[case::new_step(4, true)]
fn inputs_with_one_determinism_time_share_one_round_deadline(
    #[case] second_time_offset_ms: u64,
    #[case] second_reads_on: bool,
) {
    // Prepare
    let mut config = config();
    config.settings.tools.programmatic.max_round_ms = Some(1_000);
    let mut session = HarnessSession::create(config).expect("session creates");
    let manual = ManualClock::new();
    session.use_round_clock(manual.clock());
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-host-step", "read the files", "queue"),
    )));
    let pending = accepted_value(session.apply(input(
        2,
        run_typescript_completions(
            dispatched_action_id(&started),
            &[
                (
                    "program-first",
                    "async function main() { return tools.file_system.read_file({ path: 'first.txt' }); }",
                ),
                (
                    "program-second",
                    "async function main() { await tools.file_system.read_file({ path: 'second.txt' }); return tools.file_system.read_file({ path: 'third.txt' }); }",
                ),
            ],
        ),
    )));
    let first_read = read_action(&pending, "first.txt").expect("first program reads");
    let second_read = read_action(&pending, "second.txt").expect("second program reads");

    // Do
    accepted_value(session.apply(input_at(
        3,
        3,
        programmatic_read_result(first_read, "first"),
    )));
    // Longer than the limit, as when the first input's programs computed that long.
    manual.advance(std::time::Duration::from_millis(1_100));
    let second = accepted_value(session.apply(input_at(
        4,
        second_time_offset_ms,
        programmatic_read_result(second_read, "second"),
    )));

    // Assert
    assert_eq!(
        read_action(&second, "third.txt").is_some(),
        second_reads_on,
        "{second}"
    );
    if !second_reads_on {
        let text = parent_tool_message(&second, "program-second").to_string();
        assert!(text.contains("had no time left to run"), "{text}");
        assert!(text.contains("its 1 s execution limit"), "{text}");
        assert_eq!(
            finished_tool_error_code(&second, "program-second"),
            Some("program_round_no_time_left"),
            "{second}"
        );
    }
}

/// One `run_typescript` program run through the Step Protocol, with what
/// Core returned and kept after each input.
struct ProgramRun {
    /// Each apply result and the checkpoint after it, in order.
    transitions: Vec<(Value, Value)>,
    isolates_created: usize,
}

/// Runs `source` under a policy that denies `file_system.read_file` and
/// allows every other tool, with the program settings `settings` sets. The
/// Host completes each tool call Core sends, a
/// `file_system.write_file`, one per input; each Host input comes
/// `host_delay_ms` after the previous one. Stops when Core sends no tool call.
/// With `edit_saved`, the Session is restored before the first Host result
/// from its checkpoint as `edit_saved` changes it. Rounds run on the test
/// build's manual clock, which no one advances here, so how fast the machine
/// is cannot end a round and change the path the compared runs take.
fn run_program_under_read_denial(
    source: &str,
    host_delay_ms: u64,
    settings: impl FnOnce(&mut ProgrammaticToolSettings),
    edit_saved: Option<fn(&mut Value)>,
) -> ProgramRun {
    let mut config = config();
    config.settings.tools.permissions = Some(
        serde_json::from_value(json!({
            "rules": [{
                "tools": ["file_system.read_file"],
                "decision": "deny",
                "allowlist": [],
                "denylist": [],
                "sensitive": [],
            }],
            "default": "allow",
        }))
        .expect("the permission policy is valid"),
    );
    settings(&mut config.settings.tools.programmatic);
    let isolates_before = crate::core::testing::isolates_created_on_this_thread();
    let mut session = HarnessSession::create(config.clone()).expect("session creates");
    let mut transitions = Vec::new();
    let mut apply = |session: &mut HarnessSession, input| {
        let result = accepted_value(session.apply(input));
        transitions.push((result.clone(), checkpoint_value(session)));
        result
    };
    let started = apply(
        &mut session,
        input(1, user_message("turn-program", "run the program", "queue")),
    );
    let mut result = apply(
        &mut session,
        input(
            2,
            run_typescript_completions(dispatched_action_id(&started), &[("program", source)]),
        ),
    );
    let mut input_id = 2;
    let mut time_offset_ms = 2;
    let mut edit_saved = edit_saved;
    loop {
        let tool_calls = result["transition"]["next"]["directives"]
            .as_array()
            .expect("next directives are an array")
            .iter()
            .filter(|directive| directive["type"] == "dispatch")
            .map(|directive| directive["action"].clone())
            .filter(|action| action.get("call").is_some())
            .collect::<Vec<_>>();
        if tool_calls.is_empty() {
            break;
        }
        if let Some(edit) = edit_saved.take() {
            let mut saved = checkpoint_value(&session);
            edit(&mut saved);
            let checkpoint =
                crate::core::Checkpoint::load(&saved.to_string()).expect("the checkpoint loads");
            session = HarnessSession::restore(config.clone(), checkpoint, input_id)
                .expect("the session restores");
        }
        for action in tool_calls {
            input_id += 1;
            time_offset_ms += host_delay_ms;
            result = apply(
                &mut session,
                input_at(
                    input_id,
                    time_offset_ms,
                    json!({
                        "type": "tool_succeeded",
                        "action_id": action["action_id"],
                        "call_id": action["call_id"],
                        "result": {
                            "type": "success",
                            "content": [],
                            "structured_content": {
                                "path": action["call"]["arguments"]["path"],
                                "bytes_written": 1,
                                "file_existed": false,
                            },
                        },
                    }),
                ),
            );
        }
    }
    ProgramRun {
        transitions,
        isolates_created: crate::core::testing::isolates_created_on_this_thread() - isolates_before,
    }
}

const DENIED: &str = "tools.file_system.read_file({ path: 'secret.txt' })";
const ALLOWED: &str = "tools.file_system.write_file({ path: 'out.txt', content: 'x' })";

///
/// *Prepare*: A program of the given shape, under a policy that denies reads
/// and allows writes.
/// *Do*: Run it to its end through the Step Protocol twice: once as Core
/// runs it, settling denied calls while the program runs, and once
/// replaying the program after each round Core settles. The program ends
/// with a write, so its records reach a checkpoint and replay once more.
/// *Assert*: Both runs return the same transitions, with the same directives,
/// Observations and program result, and keep the same checkpoints, so the
/// program's records and a later replay of them are the same. The shapes
/// whose rounds Core can settle while the program runs take fewer isolates;
/// the others give up and replay, and take at most one more.
///
#[rstest::rstest]
#[case::sequential_denials_with_catch(
    "let n = 0; for (let i = 0; i < 5; i += 1) { try { await DENIED; } catch (e) { n += 1; } } return n;",
    true
)]
#[case::sequential_denials_with_logs(
    "let n = 0; for (let i = 0; i < 3; i += 1) { console.log('try', i); try { await DENIED; } catch (e) { console.log(e.code, e.tool); n += 1; } } return n;",
    true
)]
#[case::denied_siblings_in_promise_all(
    "try { await Promise.all([DENIED, DENIED]); } catch (e) { return [e.code, e.message]; }",
    true
)]
#[case::denied_siblings_settled_in_reverse_order(
    "const a = DENIED; const b = DENIED; const r = await Promise.allSettled([b, a]); return r.map((x) => x.status);",
    true
)]
#[case::denied_then_allowed_sibling(
    "const r = await Promise.allSettled([DENIED, ALLOWED]); return r.map((x) => x.status);",
    false
)]
#[case::allowed_then_denied_sibling(
    "const r = await Promise.allSettled([ALLOWED, DENIED]); return r.map((x) => x.status);",
    false
)]
#[case::denied_and_allowed_in_promise_all(
    "try { await Promise.all([DENIED, ALLOWED]); return 'none'; } catch (e) { return e.code; }",
    false
)]
#[case::race_of_a_denied_call_and_a_value(
    "return await Promise.race([DENIED, Promise.resolve('value')]).catch((e) => e.code);",
    false
)]
#[case::race_of_denied_calls(
    "let n = 0; for (let i = 0; i < 3; i += 1) { try { await Promise.race([DENIED, DENIED]); } catch (e) { n += 1; } } return n;",
    false
)]
#[case::uncaught_denial("await DENIED; return 'unreachable';", true)]
#[case::uncaught_denial_after_caught_ones(
    "for (let i = 0; i < 2; i += 1) { try { await DENIED; } catch (e) {} } await DENIED; return 'unreachable';",
    true
)]
#[case::denials_around_a_host_call(
    "let n = 0; for (let i = 0; i < 3; i += 1) { try { await DENIED; } catch (e) { n += 1; } } await ALLOWED; for (let i = 0; i < 3; i += 1) { try { await DENIED; } catch (e) { n += 1; } } return n;",
    true
)]
#[case::time_read_in_the_loop(
    "let n = 0; for (let i = 0; i < 3; i += 1) { const t = Date.now(); try { await DENIED; } catch (e) { n += t > 0 ? 1 : 0; } } return n;",
    false
)]
#[case::random_after_the_last_denial(
    "let n = 0; for (let i = 0; i < 3; i += 1) { try { await DENIED; } catch (e) { n += 1; } } return [n, Math.random()];",
    true
)]
#[case::step_before_denials(
    "const v = await step(() => 2); let n = 0; for (let i = 0; i < 3; i += 1) { try { await DENIED; } catch (e) { n += v; } } return n;",
    false
)]
#[case::concurrent_branch_reads_time_after_a_denial(
    "const p = DENIED.catch((e) => e.code); await null; const t = Date.now(); const code = await p; let n = 0; for (let i = 0; i < 2; i += 1) { try { await DENIED; } catch (e) { n += 1; } } return [code, t > 0, n];",
    false
)]
#[case::invalid_call_beside_a_denial(
    "const r = await Promise.allSettled([DENIED, tools.file_system.read_file({})]); return r.map((x) => x.reason.code);",
    false
)]
#[case::denials_after_a_host_call_and_repeated_reads(
    "await ALLOWED; let n = 0; for (let i = 0; i < 12; i += 1) { try { await DENIED; } catch (e) { n += 1; } } return n;",
    true
)]
#[case::large_denied_calls_past_the_settled_source_size(
    "let n = 0; for (let i = 0; i < 8; i += 1) { try { await tools.file_system.read_file({ path: String(i).repeat(200000) }); } catch (e) { n += 1; } } return n;",
    true
)]
#[case::step_in_the_tick_of_a_denied_call(
    "const p = DENIED.catch((e) => e.code); const v = await step(() => 2); return [await p, v];",
    false
)]
#[case::steps_in_the_ticks_of_denied_calls(
    "let n = 0; for (let i = 0; i < 3; i += 1) { const p = DENIED.catch(() => 1); n += (await step(() => 1)) + (await p); } return n;",
    false
)]
#[case::time_read_in_the_tick_of_a_denied_call(
    "let n = 0; for (let i = 0; i < 3; i += 1) { const p = DENIED.catch((e) => e.code); const t = Date.now(); n += (await p) === 'permission_denied' && t > 0 ? 1 : 0; } return n;",
    true
)]
#[case::random_read_in_the_tick_of_a_denied_call(
    "const r = []; for (let i = 0; i < 3; i += 1) { const p = DENIED.catch((e) => e.code); r.push(Math.random()); await p; } return r;",
    true
)]
fn settling_denied_rounds_in_the_program_matches_their_replay(
    #[case] body: &str,
    #[case] settles_in_place: bool,
) {
    // Do
    let (in_place, replayed) = run_in_place_and_by_replay(body, |settings| {
        settings.max_elapsed_ms = 300_000;
    });

    // Assert
    assert_same_transitions(&in_place, &replayed);
    if settles_in_place {
        assert!(
            in_place.isolates_created < replayed.isolates_created,
            "in place {} isolates, replayed {}",
            in_place.isolates_created,
            replayed.isolates_created
        );
    } else {
        assert!(
            in_place.isolates_created <= replayed.isolates_created + 1,
            "in place {} isolates, replayed {}",
            in_place.isolates_created,
            replayed.isolates_created
        );
    }
}

/// Runs a program with `body` (which may use `DENIED` and `ALLOWED`) to its
/// end twice, as `run_program_under_read_denial` does: once as Core
/// runs it, settling denied calls while the program runs, and once
/// replaying the program after each round Core settles. The program ends
/// with a write, so its records reach a checkpoint and replay once more.
fn run_in_place_and_by_replay(
    body: &str,
    settings: impl Fn(&mut ProgrammaticToolSettings),
) -> (ProgramRun, ProgramRun) {
    let source = format!(
        "async function main() {{ const result = await (async () => {{ {} }})(); await {ALLOWED}; return result; }}",
        body.replace("DENIED", DENIED).replace("ALLOWED", ALLOWED)
    );
    let in_place = run_program_under_read_denial(&source, 1, &settings, None);
    let replayed = {
        let _replay = crate::core::testing::settle_rounds_by_replay();
        run_program_under_read_denial(&source, 1, &settings, None)
    };
    (in_place, replayed)
}

fn assert_same_transitions(in_place: &ProgramRun, replayed: &ProgramRun) {
    assert_eq!(in_place.transitions.len(), replayed.transitions.len());
    for (index, (in_place, replayed)) in in_place
        .transitions
        .iter()
        .zip(&replayed.transitions)
        .enumerate()
    {
        assert_eq!(in_place.0, replayed.0, "transition {index} differs");
        assert_eq!(in_place.1, replayed.1, "checkpoint {index} differs");
    }
}

///
/// *Prepare*: A program that sends two denied reads at once, three times,
/// under an effect limit of four.
/// *Do*: Run it as Core runs it and by replay, as above.
/// *Assert*: Both stop the program at its fifth call with the same error,
/// transitions and checkpoints: rounds settled while the program runs count
/// the calls of the rounds before them, as a replay counts the calls it
/// replays.
///
#[test]
fn settling_denied_rounds_counts_effects_as_their_replay() {
    // Prepare
    let body = "for (let i = 0; i < 3; i += 1) { await Promise.allSettled([DENIED, DENIED]); } return 'done';";

    // Do
    let (in_place, replayed) = run_in_place_and_by_replay(body, |settings| {
        settings.max_effects = 4;
    });

    // Assert
    assert_same_transitions(&in_place, &replayed);
    let last = &in_place.transitions.last().expect("the program ran").0;
    assert!(
        last.to_string().contains("exceeded maxProgramEffects (4)"),
        "{last}"
    );
    assert!(in_place.isolates_created < replayed.isolates_created);
}

///
/// *Prepare*: A program that tries five denied reads one after another, in
/// a session with the round limit a Workflows host sets.
/// *Do*: Run it as Core runs it and by replay, as above.
/// *Assert*: Both return the same transitions and checkpoints, and Core
/// runs the program in fewer isolates.
///
#[test]
fn settling_denied_rounds_under_a_host_round_limit_matches_their_replay() {
    // Prepare
    let body = "let n = 0; for (let i = 0; i < 5; i += 1) { try { await DENIED; } catch (e) { n += 1; } } return n;";

    // Do
    let (in_place, replayed) = run_in_place_and_by_replay(body, |settings| {
        settings.max_round_ms = Some(2_000);
    });

    // Assert
    assert_same_transitions(&in_place, &replayed);
    assert!(in_place.isolates_created < replayed.isolates_created);
}

///
/// *Prepare*: A program that waits for a write, then tries three reads Core
/// denies, then waits for a second write. While it waits for the first
/// write, the Session is restored from a checkpoint whose first operation
/// holds a field a newer build wrote.
/// *Do*: Run it as Core runs it and by replay, as above.
/// *Assert*: Both return the same transitions and checkpoints, and while the
/// program waits for its second write, after Core settled the denied reads,
/// the first operation still holds the newer build's field (ADR 0044 rule 7),
/// as it does after a replay.
///
#[test]
fn settling_denied_rounds_keeps_a_newer_builds_fields_as_their_replay() {
    // Prepare
    let source = format!(
        "async function main() {{ await {ALLOWED}; let n = 0; for (let i = 0; i < 3; i += 1) {{ try {{ await {DENIED}; }} catch (e) {{ n += 1; }} }} await {ALLOWED}; return n; }}"
    );
    fn first_operation(checkpoint: &mut Value) -> &mut Value {
        &mut checkpoint["turn"]["phase"]["batch"]["executions"][0]["execution"]["operations"][0]
    }
    let add_newer_field: fn(&mut Value) = |saved| {
        first_operation(saved)["saved_by_newer_build"] = json!(1);
    };
    let unlimited = |settings: &mut ProgrammaticToolSettings| settings.max_elapsed_ms = 300_000;

    // Do
    let in_place = run_program_under_read_denial(&source, 1, unlimited, Some(add_newer_field));
    let replayed = {
        let _replay = crate::core::testing::settle_rounds_by_replay();
        run_program_under_read_denial(&source, 1, unlimited, Some(add_newer_field))
    };

    // Assert
    assert_same_transitions(&in_place, &replayed);
    let mut waiting_for_second_write = in_place
        .transitions
        .iter()
        .map(|(_, checkpoint)| checkpoint.clone())
        .find(|checkpoint| {
            checkpoint["turn"]["phase"]["batch"]["executions"][0]["execution"]["operations"]
                .as_array()
                .is_some_and(|operations| operations.len() == 5)
        })
        .expect("a checkpoint while the program waits for its second write");
    assert_eq!(
        first_operation(&mut waiting_for_second_write)["saved_by_newer_build"],
        json!(1)
    );
    assert!(in_place.isolates_created < replayed.isolates_created);
}

///
/// *Prepare*: A program that waits for a write, then tries reads Core denies,
/// with a 1 s time budget.
/// *Do*: Run it twice as above; the write's result comes 2 s after the
/// program started, past its budget.
/// *Assert*: Both runs stop the program before its first read with the same
/// budget error, transitions and checkpoints.
///
#[test]
fn a_program_past_its_time_budget_stops_the_same_way_with_or_without_replay() {
    // Prepare
    let source = format!(
        "async function main() {{ await {ALLOWED}; let n = 0; for (let i = 0; i < 3; i += 1) {{ try {{ await {DENIED}; }} catch (e) {{ n += 1; }} }} return n; }}"
    );

    // Do
    let with_budget = |settings: &mut ProgrammaticToolSettings| settings.max_elapsed_ms = 1_000;
    let in_place = run_program_under_read_denial(&source, 2_000, with_budget, None);
    let replayed = {
        let _replay = crate::core::testing::settle_rounds_by_replay();
        run_program_under_read_denial(&source, 2_000, with_budget, None)
    };

    // Assert
    assert_eq!(in_place.transitions, replayed.transitions);
    let last = &in_place.transitions.last().expect("the program ran").0;
    assert!(last.to_string().contains("ProgramBudgetExceeded"), "{last}");
}

/// The error code of the `tool_execution_finished` observation for `call_id`, if it failed.
fn finished_tool_error_code<'a>(result: &'a Value, call_id: &str) -> Option<&'a str> {
    result["transition"]["observations"]
        .as_array()
        .expect("observations are an array")
        .iter()
        .find(|observation| {
            observation["type"] == "tool_execution_finished" && observation["call_id"] == call_id
        })?["result"]["error"]["code"]
        .as_str()
}

///
/// *Prepare*: Two programmatic provided tools taking `{"id": integer}`, one denied by policy and
/// one allowed, called with `{"id": 5000000000}` inside a `run_typescript` program.
/// *Do*: Run the program to completion both with in-place settlement and by replay.
/// *Assert*: Both paths produce byte-identical transitions and checkpoints, keep integer
/// `5000000000` (no `.0`) on both the denied operation and the dispatched pending call, and settle
/// the denied calls in fewer isolates in place.
///
#[test]
fn settling_denied_rounds_with_large_integers_matches_replay() {
    // Prepare
    let schema = json!({
        "type": "object",
        "properties": {"id": {"type": "integer"}},
        "required": ["id"],
        "additionalProperties": false,
    });
    let mut cfg = config();
    cfg.capabilities.tool_groups = serde_json::from_value(json!([{
        "name": "api",
        "tools": [
            {"name": "denied_item", "description": "Denied lookup.", "input_schema": schema, "exposure": "programmatic"},
            {"name": "fetch_item", "description": "Allowed lookup.", "input_schema": schema, "exposure": "programmatic"},
        ],
    }]))
    .expect("provided tool configuration is valid");
    cfg.settings.tools.permissions = Some(
        serde_json::from_value(json!({
            "rules": [{"tools": ["api.denied_item"], "decision": "deny", "allowlist": [], "denylist": [], "sensitive": []}],
            "default": "allow",
        }))
        .expect("permission policy is valid"),
    );
    cfg.settings.tools.programmatic.max_elapsed_ms = 300_000;
    let source = r#"
async function main() {
  let denied = 0;
  for (let i = 0; i < 2; i += 1) {
    try { await tools.api.denied_item({ id: 5000000000 }); } catch (e) { if (e.code === 'permission_denied') denied += 1; }
  }
  const fetched = await tools.api.fetch_item({ id: 5000000000 });
  return { denied, id: fetched.id };
}
"#;
    let run_once = |cfg: &HarnessConfig| -> ProgramRun {
        let before = crate::core::testing::isolates_created_on_this_thread();
        let mut session = HarnessSession::create(cfg.clone()).expect("session creates");
        let mut transitions = Vec::new();
        let mut apply = |session: &mut HarnessSession, inp| {
            let res = accepted_value(session.apply(inp));
            transitions.push((res.clone(), checkpoint_value(session)));
            res
        };
        let started = apply(
            &mut session,
            input(1, user_message("turn-large-int", "fetch item", "queue")),
        );
        let pending = apply(
            &mut session,
            input(
                2,
                run_typescript_completions(dispatched_action_id(&started), &[("program", source)]),
            ),
        );
        let action = &pending["transition"]["next"]["directives"][0]["action"];
        apply(
            &mut session,
            input(
                3,
                json!({
                    "type": "tool_succeeded",
                    "action_id": action["action_id"],
                    "call_id": action["call_id"],
                    "result": {"type": "success", "content": [], "structured_content": {"id": 5_000_000_000_u64}},
                }),
            ),
        );
        ProgramRun {
            transitions,
            isolates_created: crate::core::testing::isolates_created_on_this_thread() - before,
        }
    };

    // Do
    let in_place = run_once(&cfg);
    let replayed = {
        let _replay = crate::core::testing::settle_rounds_by_replay();
        run_once(&cfg)
    };

    // Assert
    assert_same_transitions(&in_place, &replayed);
    assert_eq!(
        serde_json::to_string(&in_place.transitions).unwrap(),
        serde_json::to_string(&replayed.transitions).unwrap()
    );
    let (pending_transition, pending_checkpoint) = &in_place.transitions[1];
    let pending_args =
        &pending_transition["transition"]["next"]["directives"][0]["action"]["call"]["arguments"];
    let denied_args = &pending_checkpoint["turn"]["phase"]["batch"]["executions"][0]["execution"]["operations"]
        [0]["function"]["arguments"];
    for args in [pending_args, denied_args] {
        assert_eq!(args["id"].as_u64(), Some(5_000_000_000));
        assert_eq!(serde_json::to_string(args).unwrap(), r#"{"id":5000000000}"#);
    }
    assert!(in_place.isolates_created < replayed.isolates_created);
}
