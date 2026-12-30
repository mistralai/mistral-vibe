use super::*;
use crate::core::{
    InputModality, LargeOutputPolicy, ProvidedToolDefinition, ProvidedToolExposure,
    ToolGroupDefinition,
};

fn large_output_config(exposure: ProvidedToolExposure) -> HarnessConfig {
    let mut harness_config = config();
    harness_config.settings.tools.large_output = LargeOutputPolicy::Filesystem {
        max_output_tokens: 20,
        model_visible_output_tokens: 5,
    };
    harness_config
        .capabilities
        .tool_groups
        .push(ToolGroupDefinition {
            name: "data".to_string(),
            description: "Data tools".to_string(),
            metadata: None,
            icon_url: None,
            skills: Vec::new(),
            tools: vec![ProvidedToolDefinition {
                name: "large_lookup".to_string(),
                description: "Return lookup data".to_string(),
                input_schema: json!({"type": "object"}),
                output_schema: None,
                exposure,
                direct_name: None,
            }],
        });
    harness_config
}

fn provided_action(arguments: Value) -> Value {
    json!({
        "type": "provided_tool_call",
        "call": {
            "type": "provided",
            "group_name": "data",
            "tool_name": "large_lookup",
            "arguments": arguments,
        },
    })
}

fn serialized_observation(
    turn_id: &str,
    call_id: &str,
    tool_name: &str,
    serialized_char_count: usize,
) -> Value {
    json!({
        "type": "large_output_serialized",
        "turn_id": turn_id,
        "call_id": call_id,
        "tool_name": tool_name,
        "serialized_char_count": serialized_char_count,
    })
}

fn filesystem_succeeded(action: &Value, path: &str) -> Value {
    json!({
        "type": "filesystem_succeeded",
        "action_id": action["action_id"],
        "result": {
            "type": "write",
            "model_path": path,
        },
    })
}

fn filesystem_failed(action: &Value, message: &str) -> Value {
    json!({
        "type": "filesystem_failed",
        "action_id": action["action_id"],
        "error": {
            "code": "filesystem_write_failed",
            "message": message,
            "retryable": false,
            "details": null,
        },
    })
}

/// The start and end of ASCII `text`, `cap` characters in all, around a
/// marker naming how many characters were omitted.
fn cut_middle(text: &str, cap: usize) -> String {
    let head = cap.div_ceil(2);
    let tail = cap - head;
    format!(
        "{}\n[... {} characters omitted ...]\n{}",
        &text[..head],
        text.len() - cap,
        &text[text.len() - tail..],
    )
}

/// The pretty JSON of `{"text": text}` with `text` cut to the longest length
/// that fits `limit`.
fn text_field_excerpt(text: &str, limit: usize) -> String {
    (0..=limit)
        .rev()
        .map(|cap| serde_json::to_string_pretty(&json!({"text": cut_middle(text, cap)})).unwrap())
        .find(|excerpt| excerpt.encode_utf16().count() <= limit)
        .unwrap()
}

fn saved_receipt(
    path: &str,
    serialized: &str,
    max_output_characters: usize,
    preview_characters: usize,
    excerpt: &str,
    type_definition: &str,
) -> String {
    format!(
        "<system>The tool output is large. To preserve your context window, it was saved to the file system under {path}.\nOutput size: {} characters\nMax size before saving: {max_output_characters} characters\nThe excerpt below keeps about {preview_characters} characters of the tool response: the start and end of each long text field, or of the whole response, with the middle omitted.</system>\n<truncated-output>\n{excerpt}\n</truncated-output>\n<output-type>{type_definition}</output-type>\n<system>Remember: The full content was saved to {path}.\nRead the JSON's inferred type definition from the <output-type> tag first. To see an omitted part, extract the field you need with `jq` and search or slice it with `grep`, or page through the file with `read_file` using `offset` and `limit`.</system>",
        serialized.encode_utf16().count(),
    )
}

fn too_large_result(code: &str, message: &str, limit_bytes: usize) -> Value {
    json!({
        "type": "failure",
        "content": [{"type": "text", "text": message}],
        "error": {
            "code": code,
            "message": message,
            "retryable": false,
            "details": {"limit_bytes": limit_bytes},
        },
    })
}

/// The `run_typescript` failure for a replay over the memory limit, and its
/// content: the error, then the call list with `call_lines`.
fn memory_limit_failure(operation_count: usize, call_lines: &[&str]) -> (Value, Value) {
    let memory_error = json!({
        "name": "MemoryLimitError",
        "message": format!("run_typescript exceeded its 16 MiB memory limit with {operation_count} recorded operations. Retry with fewer tool calls in each run_typescript block, request smaller tool results, or split the work across multiple run_typescript calls. Return only the fields needed for the next step instead of every full tool result."),
        "details": {
            "memoryLimitMiB": 16,
            "operationCount": operation_count,
        },
    });
    let failure_text = format!(
        "run_typescript failed: {}",
        serde_json::to_string(&memory_error).unwrap()
    );
    let failure_content = json!([
        {"type": "text", "text": failure_text},
        {
            "type": "text",
            "text": program_call_summary(call_lines),
        },
    ]);
    let failure_result = json!({
        "type": "failure",
        "content": failure_content,
        "error": {
            "code": "MemoryLimitError",
            "message": memory_error["message"],
            "retryable": false,
            "details": memory_error["details"],
        },
    });
    (failure_result, failure_content)
}

fn hard_limit_receipt(
    tool_name: &str,
    serialized: &str,
    hard_limit_characters: usize,
    excerpt: &str,
    type_definition: &str,
) -> String {
    format!(
        "<system>The {tool_name} tool output is unreasonably large ({} characters). To protect the context window, the hard inline safety limit is {hard_limit_characters} characters.\nThe excerpt below keeps about {hard_limit_characters} characters of the tool response: the start and end of each long text field, or of the whole response, with the middle omitted.</system>\n<truncated-output>\n{excerpt}\n</truncated-output>\n<output-type>{type_definition}</output-type>\n<system>Recovery: Retry the tool with narrower parameters, or ask for a summarized/filtered result.</system>",
        serialized.encode_utf16().count(),
    )
}

///
/// *Prepare*: A direct provided tool returns JSON above the configured Core limit.
/// *Do*: Deliver the tool result, checkpoint while its private filesystem write is pending, restore, and complete the write.
/// *Assert*: Core emits one write Action, then commits only the receipt and continues to the model.
///
#[test]
fn direct_large_output_is_written_before_the_effective_result_is_committed() {
    let turn_id = "turn-direct-large-output";
    let call_id = "direct-large";
    let value = json!({"text": "x".repeat(200)});
    let serialized = serde_json::to_string_pretty(&value).unwrap();
    let relative_path = "tool-results/large_lookup-direct-large.json";
    let resolved_path = "/home/user/tool-results/large_lookup-direct-large.json";
    let type_definition = "export interface Output {\ntext: string\n}\n";
    let receipt = saved_receipt(
        resolved_path,
        &serialized,
        80,
        20,
        &cut_middle(&serialized, 20),
        type_definition,
    );
    let effective_result = json!({
        "type": "success",
        "content": [{"type": "text", "text": receipt}],
        "structured_content": null,
    });
    let mut runtime = SynchronousRuntime::new(large_output_config(ProvidedToolExposure::Direct));
    let first_completion = runtime.start_turn(turn_id, "look up the large result");
    let calls = vec![tool_call(call_id, "large_lookup", json!({}))];
    let direct_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [provided_action(json!({}))],
        )
        .only_action();
    let direct_result = structured_tool_success(&direct_action, value);

    let write_action = runtime
        .apply(
            direct_result,
            running(turn_id)
                .dispatch(filesystem_write(relative_path))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "large_lookup",
                    serialized.encode_utf16().count(),
                )),
        )
        .only_action();
    assert_eq!(write_action["operation"]["content"], serialized);
    runtime.restart_from_checkpoint();

    let next_completion = runtime
        .apply(
            filesystem_succeeded(&write_action, resolved_path),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &direct_action, effective_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, effective_result)),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next_completion,
        "replace",
        &[
            model_system(),
            model_user_text("look up the large result"),
            model_assistant_tool_calls(&calls),
            model_tool_text(call_id, "large_lookup", &receipt),
        ],
    );
}

///
/// *Prepare*: A direct provided tool returns JSON above the configured Core limit, so its
/// private filesystem write is pending.
/// *Do*: Restore a checkpoint with a field a newer build wrote on every object of the batch:
/// the execution, its source and the source's call, the pending write and its original result.
/// *Assert*: The next checkpoint writes each field back on its own object (ADR 0044 rule 7).
///
#[test]
fn a_pending_large_output_write_writes_back_the_fields_a_newer_build_wrote() {
    // Prepare
    let turn_id = "turn-large-output-fields";
    let call_id = "direct-large";
    let value = json!({"text": "x".repeat(200)});
    let serialized = serde_json::to_string_pretty(&value).unwrap();
    let mut runtime = SynchronousRuntime::new(large_output_config(ProvidedToolExposure::Direct));
    let first_completion = runtime.start_turn(turn_id, "look up the large result");
    let direct_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &[tool_call(call_id, "large_lookup", json!({}))],
            [provided_action(json!({}))],
        )
        .only_action();
    runtime.apply(
        structured_tool_success(&direct_action, value),
        running(turn_id)
            .dispatch(filesystem_write(
                "tool-results/large_lookup-direct-large.json",
            ))
            .observe(serialized_observation(
                turn_id,
                call_id,
                "large_lookup",
                serialized.encode_utf16().count(),
            )),
    );
    let saved = runtime.checkpoint_with_a_newer_field_on_every_batch_object();

    // Do
    runtime.restore_checkpoint_value(
        saved.clone(),
        large_output_config(ProvidedToolExposure::Direct),
    );

    // Assert
    assert_eq!(runtime.checkpoint_value(), saved);
}

///
/// *Prepare*: A direct provided tool call sent to the Runtime, restored from a checkpoint whose
/// execution object and call object each hold a field a newer build wrote.
/// *Do*: The tool returns JSON above the configured Core limit, so the call's private
/// filesystem write is pending, with the call as its source.
/// *Assert*: The next checkpoint loads; the pending write, a new object, does not carry the
/// field of the stage that ended, and the source's call, the same object, keeps its own
/// (ADR 0044 rule 7).
///
#[test]
fn a_direct_call_whose_output_is_written_keeps_its_call_fields() {
    // Prepare
    let turn_id = "turn-large-output-call-fields";
    let call_id = "direct-large";
    let value = json!({"text": "x".repeat(200)});
    let serialized = serde_json::to_string_pretty(&value).unwrap();
    let config = large_output_config(ProvidedToolExposure::Direct);
    let mut runtime = SynchronousRuntime::new(config.clone());
    let first_completion = runtime.start_turn(turn_id, "look up the large result");
    let direct_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &[tool_call(call_id, "large_lookup", json!({}))],
            [provided_action(json!({}))],
        )
        .only_action();
    let mut saved = runtime.checkpoint_value();
    let execution = &mut saved["turn"]["phase"]["batch"]["executions"][0];
    assert_eq!(execution["type"], "direct_pending");
    execution["saved_by_newer_build"] = json!(1);
    execution["call"]["call_saved_by_newer_build"] = json!(2);
    runtime.restore_checkpoint_value(saved, config);

    // Do
    runtime.apply(
        structured_tool_success(&direct_action, value),
        running(turn_id)
            .dispatch(filesystem_write(
                "tool-results/large_lookup-direct-large.json",
            ))
            .observe(serialized_observation(
                turn_id,
                call_id,
                "large_lookup",
                serialized.encode_utf16().count(),
            )),
    );

    // Assert
    let next = runtime.checkpoint_value();
    crate::core::Checkpoint::load(&next.to_string()).expect("the next checkpoint loads");
    let execution = &next["turn"]["phase"]["batch"]["executions"][0];
    assert_eq!(execution["saved_by_newer_build"], Value::Null);
    assert_eq!(
        execution["source"]["call"]["call_saved_by_newer_build"],
        json!(2)
    );
}

///
/// *Prepare*: A direct provided tool returns JSON above the configured Core limit, and Core
/// checkpoints while its private filesystem write is pending. The checkpoint is rewritten into
/// the shape of an earlier release, which did not save how long the tool ran.
/// *Do*: Restore that checkpoint and complete the write.
/// *Assert*: Core restores it and commits the effective result without a duration.
///
#[test]
fn earlier_checkpoint_of_a_pending_large_output_write_commits_without_a_duration() {
    // Prepare
    let turn_id = "turn-earlier-large-output";
    let call_id = "direct-large";
    let value = json!({"text": "x".repeat(200)});
    let serialized = serde_json::to_string_pretty(&value).unwrap();
    let relative_path = "tool-results/large_lookup-direct-large.json";
    let resolved_path = "/home/user/tool-results/large_lookup-direct-large.json";
    let type_definition = "export interface Output {\ntext: string\n}\n";
    let receipt = saved_receipt(
        resolved_path,
        &serialized,
        80,
        20,
        &cut_middle(&serialized, 20),
        type_definition,
    );
    let effective_result = json!({
        "type": "success",
        "content": [{"type": "text", "text": receipt}],
        "structured_content": null,
    });
    let mut runtime = SynchronousRuntime::new(large_output_config(ProvidedToolExposure::Direct));
    let first_completion = runtime.start_turn(turn_id, "look up the large result");
    let direct_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &[tool_call(call_id, "large_lookup", json!({}))],
            [provided_action(json!({}))],
        )
        .only_action();
    let write_action = runtime
        .apply(
            structured_tool_success(&direct_action, value),
            running(turn_id)
                .dispatch(filesystem_write(relative_path))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "large_lookup",
                    serialized.encode_utf16().count(),
                )),
        )
        .only_action();
    let mut checkpoint = runtime.checkpoint_value();
    let source = &mut checkpoint["turn"]["phase"]["batch"]["executions"][0]["source"];
    assert_eq!(source["duration_ms"], 1);
    source
        .as_object_mut()
        .expect("the pending write names its source")
        .remove("duration_ms");

    // Do
    runtime.restore_checkpoint_value(
        checkpoint,
        large_output_config(ProvidedToolExposure::Direct),
    );

    // Assert
    runtime.apply(
        filesystem_succeeded(&write_action, resolved_path),
        running(turn_id)
            .dispatch(llm_call(1))
            .observe(tool_result_committed(
                turn_id,
                &direct_action,
                effective_result.clone(),
            ))
            .observe(tool_execution_finished(turn_id, call_id, effective_result)),
    );
}

///
/// *Prepare*: A direct result exceeds the filesystem threshold but fits the hard inline limit.
/// *Do*: Runtime reports that the private write failed.
/// *Assert*: Core commits the complete original result and continues the turn.
///
#[test]
fn failed_write_returns_the_complete_result_within_the_hard_inline_limit() {
    let turn_id = "turn-failed-write-fallback";
    let call_id = "failed-write";
    let value = json!({"text": "x".repeat(200)});
    let serialized = serde_json::to_string_pretty(&value).unwrap();
    let mut runtime = SynchronousRuntime::new(large_output_config(ProvidedToolExposure::Direct));
    let first_completion = runtime.start_turn(turn_id, "look up the large result");
    let calls = vec![tool_call(call_id, "large_lookup", json!({}))];
    let direct_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [provided_action(json!({}))],
        )
        .only_action();
    let direct_result = structured_tool_success(&direct_action, value.clone());

    let write_action = runtime
        .apply(
            direct_result.clone(),
            running(turn_id)
                .dispatch(filesystem_write(
                    "tool-results/large_lookup-failed-write.json",
                ))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "large_lookup",
                    serialized.encode_utf16().count(),
                )),
        )
        .only_action();

    let next_completion = runtime
        .apply(
            filesystem_failed(&write_action, "filesystem unavailable"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(&direct_action, &direct_result, 1),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            model_tool_text(
                call_id,
                "large_lookup",
                &serde_json::to_string(&value).unwrap(),
            ),
        ],
    );
}

///
/// *Prepare*: Disabled offloading receives a direct result above the hard inline limit.
/// *Do*: Complete the tool without any filesystem adapter.
/// *Assert*: Core emits no filesystem Action and gives the model a bounded truncation receipt.
///
#[test]
fn disabled_mode_truncates_only_results_above_the_hard_inline_limit() {
    const HARD_INLINE_CHARACTER_LIMIT: usize = 100_000;

    let turn_id = "turn-disabled-hard-limit";
    let call_id = "disabled-hard-limit";
    let value = json!({"text": "x".repeat(HARD_INLINE_CHARACTER_LIMIT * 2)});
    let serialized = serde_json::to_string_pretty(&value).unwrap();
    let type_definition = "export interface Output {\ntext: string\n}\n";
    let receipt = hard_limit_receipt(
        "large_lookup",
        &serialized,
        HARD_INLINE_CHARACTER_LIMIT,
        &text_field_excerpt(
            &"x".repeat(HARD_INLINE_CHARACTER_LIMIT * 2),
            HARD_INLINE_CHARACTER_LIMIT,
        ),
        type_definition,
    );
    let effective_result = json!({
        "type": "success",
        "content": [{"type": "text", "text": receipt}],
        "structured_content": null,
    });
    let mut harness_config = large_output_config(ProvidedToolExposure::Direct);
    harness_config.settings.tools.large_output = LargeOutputPolicy::Disabled;
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "look up the enormous result");
    let calls = vec![tool_call(call_id, "large_lookup", json!({}))];
    let direct_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [provided_action(json!({}))],
        )
        .only_action();
    let direct_result = structured_tool_success(&direct_action, value);

    let next_completion = runtime
        .apply(
            direct_result,
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "large_lookup",
                    serialized.encode_utf16().count(),
                ))
                .observe(with_duration(
                    tool_result_committed(turn_id, &direct_action, effective_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, effective_result)),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            model_tool_text(call_id, "large_lookup", &receipt),
        ],
    );
}

///
/// *Prepare*: `run_typescript` receives an oversized nested result and reduces it to a small count.
/// *Do*: Complete the nested programmatic tool call.
/// *Assert*: The nested value reaches TypeScript unchanged, no filesystem write is emitted, and only the small outer result reaches the model.
///
#[test]
fn programmatic_subtool_results_bypass_offloading() {
    let turn_id = "turn-programmatic-large-output";
    let mut runtime =
        SynchronousRuntime::new(large_output_config(ProvidedToolExposure::Programmatic));
    let first_completion = runtime.start_turn(turn_id, "count the lookup results");
    let source = "async function main() { const value = await tools.data.large_lookup({}); return { count: value.items.length }; }";
    let nested_action = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            "program-large",
            source,
            [provided_action(json!({}))],
        )
        .only_action();
    let nested_value = json!({"items": [{"text": "x".repeat(200)}]});
    let nested_result = structured_tool_success(&nested_action, nested_value);
    let outer_value = json!({"count": 1});
    let outer_serialized = serde_json::to_string_pretty(&outer_value).unwrap();

    let next_completion = runtime
        .apply(
            nested_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_tool_result(&nested_action, &nested_result, 1)
                .observe(serialized_observation(
                    turn_id,
                    "program-large",
                    "run_typescript",
                    outer_serialized.encode_utf16().count(),
                ))
                .observe_tool_execution_finished(
                    "program-large",
                    run_typescript_success(outer_value),
                ),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_typescript("program-large", source),
            model_tool_text("program-large", "run_typescript", r#"{"count":1}"#),
        ],
    );
}

///
/// *Prepare*: `run_typescript` awaits one nested call under a post-tool hook and catches its failure.
/// *Do*: Return a 9 MiB nested result, under the 16 MiB replay limit but over the 8 MiB limit for nested results, then pass the hook result through.
/// *Assert*: The hook, the committed result, and the program only ever see a small failure, and the checkpoint never holds the payload.
///
// Validates a temporary workaround, not a load-bearing contract: replace it when large results pass by reference.
#[test]
fn programmatic_result_beyond_the_nested_result_limit_fails_before_the_post_tool_hook() {
    const NESTED_RESULT_LIMIT_BYTES: usize = 8 * 1024 * 1024;

    // Prepare
    let turn_id = "turn-programmatic-replay-limit";
    let call_id = "program-replay-limit";
    let mut harness_config = large_output_config(ProvidedToolExposure::Programmatic);
    harness_config.capabilities.hook_bindings = serde_json::from_value(json!([
        {"id": "nested-post-tool", "point": "post_tool_call", "order": 0, "selector": {"type": "always"}}
    ]))
    .expect("post-tool hook configures");
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "fetch the whole trace");
    let source = "async function main() { try { const trace = await tools.data.large_lookup({}); return { length: trace.length }; } catch { return { rejected: true }; } }";
    let nested_action = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            call_id,
            source,
            [provided_action(json!({}))],
        )
        .only_action();
    let oversized_result = text_tool_success(&nested_action, &"x".repeat(9 * 1024 * 1024));
    let message = format!(
        "The tool ran, but its result is too large to return to run_typescript: it exceeds the {} MiB limit. Request a smaller result by filtering, paginating, or narrowing the query, or split the work across multiple run_typescript calls.",
        NESTED_RESULT_LIMIT_BYTES / (1024 * 1024)
    );
    let rejected_result =
        too_large_result("tool_result_too_large", &message, NESTED_RESULT_LIMIT_BYTES);

    // Do
    let post_hook = runtime
        .apply(
            oversized_result,
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["nested-post-tool"],
                json!({
                    "tool_call": {
                        "call_id": nested_action["call_id"],
                        "call": nested_action["call"],
                    },
                    "tool_result": rejected_result,
                }),
            )),
        )
        .only_action();
    let checkpoint_bytes = runtime.checkpoint_value().to_string().len();
    let outer_value = json!({"rejected": true});
    let outer_serialized = serde_json::to_string_pretty(&outer_value).unwrap();
    let next_completion = runtime
        .apply(
            hook_completed(
                &post_hook,
                "post_tool_call",
                json!({"tool_result": rejected_result}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &nested_action, rejected_result.clone()),
                    1,
                ))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "run_typescript",
                    outer_serialized.encode_utf16().count(),
                ))
                .observe_tool_execution_finished(call_id, run_typescript_success(outer_value)),
        )
        .only_action();

    // Assert
    assert!(
        checkpoint_bytes < 1024 * 1024,
        "the checkpoint must not hold the rejected payload ({checkpoint_bytes} bytes)"
    );
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_typescript(call_id, source),
            model_tool_text(call_id, "run_typescript", r#"{"rejected":true}"#),
        ],
    );
}

///
/// *Prepare*: `run_typescript` fans out four nested calls with `Promise.allSettled`.
/// *Do*: Return two 7 MiB results, a third 7 MiB result that would take the program past the 16 MiB it can replay, then a small fourth result.
/// *Assert*: The third result is committed as a small failure the checkpoint never holds, the small result is still accepted, and the program fails without failing the turn.
///
#[test]
fn programmatic_results_beyond_what_one_program_can_replay_fail_on_arrival() {
    const RETAINED_RESULTS_LIMIT_BYTES: usize = 16 * 1024 * 1024;
    const LARGE_RESULT_BYTES: usize = 7 * 1024 * 1024;

    // Prepare
    let turn_id = "turn-programmatic-retained-limit";
    let call_id = "program-retained-limit";
    let source = "async function main() { const pages = await Promise.allSettled([0, 1, 2, 3].map(page => tools.data.large_lookup({ page }))); return pages.map(page => page.status); }";
    let mut harness_config = large_output_config(ProvidedToolExposure::Programmatic);
    harness_config.settings.tools.large_output = LargeOutputPolicy::Filesystem {
        max_output_tokens: 10_000,
        model_visible_output_tokens: 5_000,
    };
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "fetch every page");
    let actions = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            call_id,
            source,
            (0..4).map(|page| provided_action(json!({"page": page}))),
        )
        .actions();
    assert_eq!(actions.len(), 4);
    let large_result = |action: &Value| text_tool_success(action, &"x".repeat(LARGE_RESULT_BYTES));
    for (index, action) in actions.iter().enumerate().take(2) {
        let result = large_result(action);
        let expected = actions[index + 1..]
            .iter()
            .fold(running(turn_id), |expected, pending| expected.keep(pending))
            .observe_tool_result(action, &result, index as u64 + 1);
        runtime.apply(result, expected);
    }
    let message = format!(
        "The tool ran, but run_typescript cannot hold its result: together with the results this program already holds it exceeds the {} MiB limit for one program. Return only the fields needed from each result, make fewer tool calls in each run_typescript block, or split the work across multiple run_typescript calls.",
        RETAINED_RESULTS_LIMIT_BYTES / (1024 * 1024)
    );
    let rejected_result = too_large_result(
        "program_results_too_large",
        &message,
        RETAINED_RESULTS_LIMIT_BYTES,
    );

    // Do
    runtime.apply(
        large_result(&actions[2]),
        running(turn_id).keep(&actions[3]).observe(with_duration(
            tool_result_committed(turn_id, &actions[2], rejected_result),
            3,
        )),
    );
    let checkpoint_bytes = runtime.checkpoint_value().to_string().len();
    let small_result = text_tool_success(&actions[3], "small page");
    let (failure_result, failure_content) = memory_limit_failure(
        4,
        &[
            "tools.data.large_lookup 1-2: done",
            "tools.data.large_lookup 3: failed, check effects",
            "tools.data.large_lookup 4: done",
        ],
    );
    let failure_serialized = serde_json::to_string_pretty(&failure_result).unwrap();
    let next_completion = runtime
        .apply(
            small_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_tool_result(&actions[3], &small_result, 4)
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "run_typescript",
                    failure_serialized.encode_utf16().count(),
                ))
                .observe_tool_execution_finished(call_id, failure_result),
        )
        .only_action();

    // Assert
    assert!(
        checkpoint_bytes < RETAINED_RESULTS_LIMIT_BYTES,
        "the checkpoint must not hold the rejected payload ({checkpoint_bytes} bytes)"
    );
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_typescript(call_id, source),
            json!({
                "role": "tool",
                "tool_call_id": call_id,
                "name": "run_typescript",
                "outcome": "failure",
                "content": failure_content,
            }),
        ],
    );
}

///
/// *Prepare*: `run_typescript` fans out four nested calls under a post-tool hook.
/// *Do*: Return 1.5 and 7.5 MiB, then 7.9 MiB while the 7.5 MiB result awaits its hook, pass both through, then grow a small result to 7.9 MiB in its hook.
/// *Assert*: A result awaiting its hook counts once, and results that would cross the limit fail on arrival and after the hook.
///
#[test]
fn programmatic_results_awaiting_a_post_tool_hook_count_once() {
    const MIB: usize = 1024 * 1024;

    // Prepare
    let turn_id = "turn-programmatic-retained-hooks";
    let call_id = "program-retained-hooks";
    let source = "async function main() { const pages = await Promise.allSettled([0, 1, 2, 3].map(page => tools.data.large_lookup({ page }))); return pages.map(page => page.status); }";
    let mut harness_config = large_output_config(ProvidedToolExposure::Programmatic);
    harness_config.settings.tools.large_output = LargeOutputPolicy::Filesystem {
        max_output_tokens: 10_000,
        model_visible_output_tokens: 5_000,
    };
    harness_config.capabilities.hook_bindings = serde_json::from_value(json!([
        {"id": "nested-post-tool", "point": "post_tool_call", "order": 0, "selector": {"type": "always"}}
    ]))
    .expect("post-tool hook configures");
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "fetch every page");
    let actions = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            call_id,
            source,
            (0..4).map(|page| provided_action(json!({"page": page}))),
        )
        .actions();
    let post_hook = || hook_call("post_tool_call", &["nested-post-tool"], Value::Null);
    let pass_through = |hook: &Value, result: &Value| {
        hook_completed(
            hook,
            "post_tool_call",
            json!({"tool_result": result["result"]}),
        )
    };
    let message = format!(
        "The tool ran, but run_typescript cannot hold its result: together with the results this program already holds it exceeds the {} MiB limit for one program. Return only the fields needed from each result, make fewer tool calls in each run_typescript block, or split the work across multiple run_typescript calls.",
        16
    );
    let rejected = too_large_result("program_results_too_large", &message, 16 * MIB);
    let first = text_tool_success(&actions[0], &"x".repeat(3 * MIB / 2));
    let first_hook = runtime
        .apply(
            first.clone(),
            running(turn_id)
                .dispatch(post_hook())
                .keep(&actions[1])
                .keep(&actions[2])
                .keep(&actions[3]),
        )
        .only_action();
    runtime.apply(
        pass_through(&first_hook, &first),
        running(turn_id)
            .keep(&actions[1])
            .keep(&actions[2])
            .keep(&actions[3])
            .observe_tool_result(&actions[0], &first, 1),
    );
    let second = text_tool_success(&actions[1], &"x".repeat(15 * MIB / 2));
    let second_hook = runtime
        .apply(
            second.clone(),
            running(turn_id)
                .dispatch(post_hook())
                .keep(&actions[2])
                .keep(&actions[3]),
        )
        .only_action();

    // Do
    let third_hook = runtime
        .apply(
            text_tool_success(&actions[2], &"x".repeat(79 * MIB / 10)),
            running(turn_id)
                .keep(&second_hook)
                .dispatch(hook_call(
                    "post_tool_call",
                    &["nested-post-tool"],
                    json!({"tool_result": rejected}),
                ))
                .keep(&actions[3]),
        )
        .only_action();
    runtime.apply(
        pass_through(&second_hook, &second),
        running(turn_id)
            .keep(&third_hook)
            .keep(&actions[3])
            .observe_tool_result(&actions[1], &second, 3),
    );
    runtime.apply(
        hook_completed(
            &third_hook,
            "post_tool_call",
            json!({"tool_result": rejected}),
        ),
        running(turn_id).keep(&actions[3]).observe(with_duration(
            tool_result_committed(turn_id, &actions[2], rejected.clone()),
            4,
        )),
    );
    let fourth_hook = runtime
        .apply(
            text_tool_success(&actions[3], "small page"),
            running(turn_id).dispatch(post_hook()),
        )
        .only_action();
    let (failure_result, failure_content) = memory_limit_failure(
        4,
        &[
            "tools.data.large_lookup 1-2: done",
            "tools.data.large_lookup 3-4: failed, check effects",
        ],
    );
    let failure_serialized = serde_json::to_string_pretty(&failure_result).unwrap();
    let grown = text_tool_success(&actions[3], &"x".repeat(79 * MIB / 10));
    let next_completion = runtime
        .apply(
            pass_through(&fourth_hook, &grown),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &actions[3], rejected.clone()),
                    7,
                ))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "run_typescript",
                    failure_serialized.encode_utf16().count(),
                ))
                .observe_tool_execution_finished(call_id, failure_result),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_typescript(call_id, source),
            json!({
                "role": "tool",
                "tool_call_id": call_id,
                "name": "run_typescript",
                "outcome": "failure",
                "content": failure_content,
            }),
        ],
    );
}

///
/// *Prepare*: `run_typescript` fans out three nested calls and holds two 5 MiB results.
/// *Do*: Return 3.5 MiB of structured content with a JSON text copy, which replay drops.
/// *Assert*: The result counts at what replay keeps and is accepted.
///
#[test]
fn programmatic_results_count_only_what_replay_keeps() {
    // Prepare
    let turn_id = "turn-programmatic-replay-size";
    let call_id = "program-replay-size";
    let source = "async function main() { const pages = await Promise.allSettled([0, 1, 2].map(page => tools.data.large_lookup({ page }))); return pages.map(page => page.status); }";
    let mut harness_config = large_output_config(ProvidedToolExposure::Programmatic);
    harness_config.settings.tools.large_output = LargeOutputPolicy::Filesystem {
        max_output_tokens: 10_000,
        model_visible_output_tokens: 5_000,
    };
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "fetch every page");
    let actions = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            call_id,
            source,
            (0..3).map(|page| provided_action(json!({"page": page}))),
        )
        .actions();
    for (index, action) in actions.iter().enumerate().take(2) {
        let result = text_tool_success(action, &"x".repeat(5 * 1024 * 1024));
        let expected = actions[index + 1..]
            .iter()
            .fold(running(turn_id), |expected, pending| expected.keep(pending))
            .observe_tool_result(action, &result, index as u64 + 1);
        runtime.apply(result, expected);
    }
    let structured = json!({"items": "y".repeat(3584 * 1024)});
    let structured_result = json!({
        "type": "tool_succeeded",
        "action_id": actions[2]["action_id"],
        "call_id": actions[2]["call_id"],
        "result": {
            "type": "success",
            "content": [{"type": "text", "text": structured.to_string()}],
            "structured_content": structured,
        },
    });
    let (failure_result, failure_content) =
        memory_limit_failure(3, &["tools.data.large_lookup 1-3: done"]);
    let failure_serialized = serde_json::to_string_pretty(&failure_result).unwrap();

    // Do
    let next_completion = runtime
        .apply(
            structured_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_tool_result(&actions[2], &structured_result, 3)
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "run_typescript",
                    failure_serialized.encode_utf16().count(),
                ))
                .observe_tool_execution_finished(call_id, failure_result),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_typescript(call_id, source),
            json!({
                "role": "tool",
                "tool_call_id": call_id,
                "name": "run_typescript",
                "outcome": "failure",
                "content": failure_content,
            }),
        ],
    );
}

///
/// *Prepare*: `run_typescript` executes two sequential `Promise.allSettled` batches containing
/// six and thirty-six programmatic tool calls, then builds a fixed memory-pressure result.
/// *Do*: Resolve every nested call with a production-sized JSON text block so final replay reaches
/// the V8 memory limit after all operations are recorded.
/// *Assert*: The final nested result is committed, `run_typescript` reports an actionable failure,
/// and the agent receives another model turn.
///
#[test]
fn sequential_programmatic_batches_report_memory_limit_and_continue() {
    const RESULT_PAYLOAD_BYTES: usize = 55_000;

    let turn_id = "turn-sequential-programmatic-batches";
    let call_id = "program-batches";
    let first_queries = (0..6)
        .map(|index| format!("first-{index}"))
        .collect::<Vec<_>>();
    let second_queries = (0..36)
        .map(|index| format!("second-{index}"))
        .collect::<Vec<_>>();
    let source = format!(
        "async function main() {{\n  const firstQueries = {};\n  const secondQueries = {};\n  const first = await Promise.allSettled(firstQueries.map(query => tools.data.large_lookup({{ query }})));\n  const second = await Promise.allSettled(secondQueries.map(query => tools.data.large_lookup({{ query }})));\n  const memoryPressure = JSON.stringify({{ value: \"x\".repeat(8 * 1024 * 1024) }});\n  return {{ first, second, totalQueries: 42, memoryPressure: JSON.parse(memoryPressure) }};\n}}",
        serde_json::to_string(&first_queries).unwrap(),
        serde_json::to_string(&second_queries).unwrap(),
    );
    let mut harness_config = large_output_config(ProvidedToolExposure::Programmatic);
    harness_config.settings.tools.large_output = LargeOutputPolicy::Filesystem {
        max_output_tokens: 10_000,
        model_visible_output_tokens: 5_000,
    };
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "run two search batches");
    let first_actions = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            call_id,
            &source,
            first_queries
                .iter()
                .map(|query| provided_action(json!({"query": query}))),
        )
        .actions();
    assert_eq!(first_actions.len(), first_queries.len());

    let nested_value = |query: &str| {
        let seed = format!("{query}:");
        let mut payload = seed.repeat(RESULT_PAYLOAD_BYTES / seed.len() + 1);
        payload.truncate(RESULT_PAYLOAD_BYTES);
        json!({
            "query": query,
            "payload": payload,
        })
    };
    let nested_result = |action: &Value, query: &str| {
        let text = serde_json::to_string(&nested_value(query)).unwrap();
        text_tool_success(action, &text)
    };
    for (index, action) in first_actions
        .iter()
        .enumerate()
        .take(first_actions.len() - 1)
    {
        let result = nested_result(action, &first_queries[index]);
        let expected = first_actions[index + 1..]
            .iter()
            .fold(running(turn_id), |expected, pending| expected.keep(pending))
            .observe_tool_result(action, &result, index as u64 + 1);
        runtime.apply(result, expected);
    }

    let last_first_action = first_actions.last().unwrap();
    let last_first_result = nested_result(last_first_action, first_queries.last().unwrap());
    let second_actions = runtime
        .apply(
            last_first_result.clone(),
            second_queries
                .iter()
                .map(|query| provided_action(json!({"query": query})))
                .fold(running(turn_id), ExpectedTransition::dispatch)
                .observe_tool_result(last_first_action, &last_first_result, 6),
        )
        .actions();
    assert_eq!(second_actions.len(), second_queries.len());

    for (index, action) in second_actions
        .iter()
        .enumerate()
        .take(second_actions.len() - 1)
    {
        let result = nested_result(action, &second_queries[index]);
        let expected = second_actions[index + 1..]
            .iter()
            .fold(running(turn_id), |expected, pending| expected.keep(pending))
            .observe_tool_result(action, &result, index as u64 + 1);
        runtime.apply(result, expected);
    }

    let last_second_action = second_actions.last().unwrap();
    let last_second_result = nested_result(last_second_action, second_queries.last().unwrap());
    let (failure_result, failure_content) =
        memory_limit_failure(42, &["tools.data.large_lookup 1-42: done"]);
    let failure_serialized = serde_json::to_string_pretty(&failure_result).unwrap();
    let next_completion = runtime
        .apply(
            last_second_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_tool_result(last_second_action, &last_second_result, 36)
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "run_typescript",
                    failure_serialized.encode_utf16().count(),
                ))
                .observe_tool_execution_finished(call_id, failure_result),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_typescript(call_id, &source),
            json!({
                "role": "tool",
                "tool_call_id": call_id,
                "name": "run_typescript",
                "outcome": "failure",
                "content": failure_content,
            }),
        ],
    );
}

///
/// *Prepare*: A local `run_typescript` call returns an oversized value without nested effects.
/// *Do*: Resolve the private filesystem write.
/// *Assert*: The outer wrapper finishes only after the write and the next model request contains the receipt.
///
#[test]
fn oversized_outer_run_typescript_result_uses_the_private_write_action() {
    let turn_id = "turn-outer-large-output";
    let call_id = "outer-large";
    let value = json!({"text": "x".repeat(200)});
    let serialized = serde_json::to_string_pretty(&value).unwrap();
    let relative_path = "tool-results/run_typescript-outer-large.json";
    let resolved_path = "/home/user/tool-results/run_typescript-outer-large.json";
    let receipt = saved_receipt(
        resolved_path,
        &serialized,
        80,
        20,
        &cut_middle(&serialized, 20),
        "export interface Output {\ntext: string\n}\n",
    );
    let mut runtime = SynchronousRuntime::new(large_output_config(ProvidedToolExposure::Direct));
    let first_completion = runtime.start_turn(turn_id, "return a large local value");
    let source = format!(
        "async function main() {{ return {{ text: {:?} }}; }}",
        "x".repeat(200)
    );

    let write_action = runtime
        .apply(
            run_typescript_completion(action_id(&first_completion), call_id, &source),
            running(turn_id)
                .dispatch(filesystem_write(relative_path))
                .observe(assistant_program_committed(
                    turn_id,
                    &first_completion,
                    call_id,
                    &source,
                ))
                .observe(core_tool_execution_started(turn_id, call_id))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "run_typescript",
                    serialized.encode_utf16().count(),
                )),
        )
        .only_action();
    assert_eq!(write_action["operation"]["content"], serialized);

    let effective_result = json!({
        "type": "success",
        "content": [{"type": "text", "text": receipt}],
        "structured_content": null,
    });
    let next_completion = runtime
        .apply(
            filesystem_succeeded(&write_action, resolved_path),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(tool_execution_finished(turn_id, call_id, effective_result)),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_typescript(call_id, &source),
            model_tool_text(call_id, "run_typescript", &receipt),
        ],
    );
}

///
/// *Prepare*: A local `run_typescript` call logs oversized stdout and returns a small value.
/// *Do*: Resolve the private filesystem write.
/// *Assert*: The saved payload includes stdout, and the model sees only the receipt.
///
#[test]
fn oversized_run_typescript_stdout_is_included_in_the_private_write() {
    let turn_id = "turn-outer-large-stdout";
    let call_id = "outer-stdout";
    let stdout = "x".repeat(200);
    let source =
        format!("async function main() {{ console.log({stdout:?}); return {{ ok: true }}; }}");
    let value = json!({"ok": true});
    let serialized = serde_json::to_string_pretty(&json!({
        "content": [
            {"type": "text", "text": serde_json::to_string(&value).unwrap()},
            {"type": "text", "text": format!("stdout:\n{stdout}")},
        ],
        "structured_content": value,
    }))
    .unwrap();
    let relative_path = "tool-results/run_typescript-outer-stdout.json";
    let resolved_path = "/home/user/tool-results/run_typescript-outer-stdout.json";
    let type_definition = "export interface Output {\ncontent: {\ntype: string\ntext: string\n}[]\nstructured_content: {\nok: boolean\n}\n}\n";
    let receipt = saved_receipt(
        resolved_path,
        &serialized,
        80,
        20,
        &cut_middle(&serialized, 20),
        type_definition,
    );
    let mut runtime = SynchronousRuntime::new(large_output_config(ProvidedToolExposure::Direct));
    let first_completion = runtime.start_turn(turn_id, "log a large local value");

    let write_action = runtime
        .apply(
            run_typescript_completion(action_id(&first_completion), call_id, &source),
            running(turn_id)
                .dispatch(filesystem_write(relative_path))
                .observe(assistant_program_committed(
                    turn_id,
                    &first_completion,
                    call_id,
                    &source,
                ))
                .observe(core_tool_execution_started(turn_id, call_id))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "run_typescript",
                    serialized.encode_utf16().count(),
                )),
        )
        .only_action();
    assert_eq!(write_action["operation"]["content"], serialized);

    let effective_result = json!({
        "type": "success",
        "content": [{"type": "text", "text": receipt}],
        "structured_content": null,
    });
    let next_completion = runtime
        .apply(
            filesystem_succeeded(&write_action, resolved_path),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(tool_execution_finished(turn_id, call_id, effective_result)),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_typescript(call_id, &source),
            model_tool_text(call_id, "run_typescript", &receipt),
        ],
    );
}

///
/// *Prepare*: Filesystem offloading is configured far below the size of one `read_file` page.
/// *Do*: The Runtime returns the large page for a direct `read_file` call.
/// *Assert*: Core commits the page itself and continues, with no filesystem write and no large-output Observation.
///
#[test]
fn file_read_pages_are_not_offloaded() {
    let arguments = json!({"path": "big.txt", "offset": 0, "limit": 200});
    let page = json!({
        "path": "big.txt",
        "content": "x\n".repeat(200),
        "file_size_bytes": 4_000,
        "returned_bytes": 400,
        "offset": 0,
        "lines_read": 200,
        "was_truncated": true,
        "total_lines": 2_000,
        "next_offset": 200,
    });
    assert_page_is_not_offloaded(
        large_output_config(ProvidedToolExposure::Direct),
        ("read_file", "file_system.read_file"),
        arguments,
        page,
    );
}

fn assert_page_is_not_offloaded(
    harness_config: HarnessConfig,
    (model_name, runtime_name): (&str, &str),
    arguments: Value,
    page: Value,
) {
    // Prepare
    let turn_id = "turn-large-page";
    let call_id = "large-page";
    let mut runtime = SynchronousRuntime::new(harness_config);
    let first_completion = runtime.start_turn(turn_id, "read the large page");
    let calls = vec![tool_call(call_id, model_name, arguments.clone())];
    let read_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [runtime_tool(runtime_name, arguments)],
        )
        .only_action();
    let read_result = structured_tool_success(&read_action, page.clone());

    // Do
    let next_completion = runtime
        .apply(
            read_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(&read_action, &read_result, 1),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            model_tool_text(call_id, model_name, &serde_json::to_string(&page).unwrap()),
        ],
    );
}

fn screenshot_config(image_input: bool) -> HarnessConfig {
    let mut harness_config = large_output_config(ProvidedToolExposure::Direct);
    harness_config.settings.tools.large_output = LargeOutputPolicy::Filesystem {
        max_output_tokens: 10_000,
        model_visible_output_tokens: 10_000,
    };
    if !image_input {
        harness_config.settings.context.model_facts.input_modalities = vec![InputModality::Text];
    }
    harness_config
}

/// The tool message of a 300 KB screenshot saved to a file, as the model
/// receives it.
fn completion_after_large_screenshot(image_input: bool) -> Value {
    let turn_id = "turn-large-screenshot";
    let call_id = "screenshot";
    let image = json!({
        "type": "resource",
        "resource": {
            "uri": "file:///tmp/mistralai-vibe-session-s/attachments/a.png",
            "mimeType": "image/png",
            "blob": "A".repeat(400_000),
        },
    });
    let content = json!([{"type": "text", "text": "a screenshot"}, image]);
    let mut runtime = SynchronousRuntime::new(screenshot_config(image_input));
    let first_completion = runtime.start_turn(turn_id, "take a screenshot");
    let calls = vec![tool_call(call_id, "large_lookup", json!({}))];
    let direct_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [provided_action(json!({}))],
        )
        .only_action();
    let direct_result = json!({
        "type": "tool_succeeded",
        "action_id": direct_action["action_id"],
        "call_id": direct_action["call_id"],
        "result": {"type": "success", "content": content},
    });
    // The serialization holds the image's placeholder, never its data.
    let serialized = serde_json::to_string_pretty(&json!({"content": [
        {"type": "text", "text": "a screenshot"},
        {
            "type": "text",
            "text": "[Image] [resource: file:///tmp/mistralai-vibe-session-s/attachments/a.png]",
        },
    ]}))
    .unwrap();
    let next_completion = runtime
        .apply(
            direct_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "large_lookup",
                    serialized.encode_utf16().count(),
                ))
                .observe_completed_tool_result(&direct_action, &direct_result, 1),
        )
        .only_action();
    next_completion["model_input"]["messages"]["messages"]
        .as_array()
        .expect("completion action has model messages")
        .iter()
        .find(|message| message["role"] == "tool")
        .expect("the completion carries the tool message")
        .clone()
}

///
/// *Prepare*: A text-only model, and a tool that returns a 300 KB screenshot saved to a file.
/// *Do*: Complete the tool call.
/// *Assert*: Core writes no large-output file, and the model gets the text and the placeholder
/// with the file link.
///
#[test]
fn text_only_model_gets_the_link_of_a_large_saved_screenshot() {
    // Do
    let tool_message = completion_after_large_screenshot(false);

    // Assert
    assert_eq!(
        tool_message["content"],
        json!([
            {"type": "text", "text": "a screenshot"},
            {
                "type": "text",
                "text": "[Image] [resource: file:///tmp/mistralai-vibe-session-s/attachments/a.png]",
            },
        ])
    );
}

///
/// *Prepare*: A vision model, and a tool that returns a 300 KB screenshot.
/// *Do*: Complete the tool call.
/// *Assert*: Core writes no large-output file, and the model gets the image itself.
///
#[test]
fn vision_model_gets_a_large_screenshot_itself() {
    // Do
    let tool_message = completion_after_large_screenshot(true);

    // Assert
    let content = tool_message["content"].as_array().unwrap();
    assert_eq!(content[1]["type"], "image");
    assert_eq!(content[1]["data"].as_str().unwrap().len(), 400_000);
}

///
/// *Prepare*: A tool returns text above the Core limit and a source image.
/// *Do*: Deliver the result, then complete the private write.
/// *Assert*: The written file holds the image's source as text, never the image;
/// the committed result is the receipt, a notice, then the source image, which
/// reaches the model.
///
#[test]
fn a_source_image_follows_the_notice_of_a_saved_large_output() {
    let turn_id = "turn-large-output-source-image";
    let call_id = "large-source";
    let source_image = json!({
        "type": "image",
        "data": "",
        "mimeType": "image/png",
        "_meta": {"ai.mistral.agents/source": {"version": 1, "type": "uri", "uri": "upload://agents/chart"}},
    });
    let relative_path = "tool-results/large_lookup-large-source.json";
    let resolved_path = "/home/user/tool-results/large_lookup-large-source.json";
    let serialized = serde_json::to_string_pretty(&json!({"content": [
        {"type": "text", "text": "x".repeat(200)},
        {"type": "text", "text": "[Image] [resource: upload://agents/chart]"},
    ]}))
    .unwrap();
    let mut runtime = SynchronousRuntime::new(large_output_config(ProvidedToolExposure::Direct));
    let first_completion = runtime.start_turn(turn_id, "chart the data");
    let calls = vec![tool_call(call_id, "large_lookup", json!({}))];
    let direct_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [provided_action(json!({}))],
        )
        .only_action();
    let direct_result = json!({
        "type": "tool_succeeded",
        "action_id": direct_action["action_id"],
        "call_id": direct_action["call_id"],
        "result": {
            "type": "success",
            "content": [{"type": "text", "text": "x".repeat(200)}, source_image],
        },
    });
    let write_action = runtime
        .apply(
            direct_result,
            running(turn_id)
                .dispatch(filesystem_write(relative_path))
                .observe(serialized_observation(
                    turn_id,
                    call_id,
                    "large_lookup",
                    serialized.encode_utf16().count(),
                )),
        )
        .only_action();
    assert_eq!(write_action["operation"]["content"], serialized);
    let write_result = filesystem_succeeded(&write_action, resolved_path);
    let effective_result = runtime.preview_observations(write_result.clone())[0]["result"].clone();

    let next_completion = runtime
        .apply(
            write_result,
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &direct_action, effective_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(
                    turn_id,
                    call_id,
                    effective_result.clone(),
                )),
        )
        .only_action();

    let content = effective_result["content"].as_array().unwrap();
    let receipt = content[0]["text"].as_str().unwrap();
    assert!(receipt.starts_with("<system>The tool output is large."));
    assert!(receipt.ends_with(
        "<system>The images of the tool output follow this notice. The text above shows [Image] in their place.</system>"
    ));
    assert_eq!(content[1..], *std::slice::from_ref(&source_image));
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            json!({
                "role": "tool",
                "tool_call_id": call_id,
                "name": "large_lookup",
                "outcome": "success",
                "content": [{"type": "text", "text": receipt}, source_image],
            }),
        ],
    );
}

///
/// *Prepare*: A tool returns text above the Core limit and a source image, and
/// the checkpoint taken while its large output is written has that source made
/// malformed.
/// *Do*: Restore the checkpoint.
/// *Assert*: Core refuses it, naming the pending write's result.
///
#[test]
fn a_restored_large_output_write_cannot_hold_a_malformed_source_image() {
    // Prepare
    let turn_id = "turn-large-output-malformed-source";
    let call_id = "large-malformed-source";
    let relative_path = "tool-results/large_lookup-large-malformed-source.json";
    let serialized = serde_json::to_string_pretty(&json!({"content": [
        {"type": "text", "text": "x".repeat(200)},
        {"type": "text", "text": "[Image] [resource: upload://agents/chart]"},
    ]}))
    .unwrap();
    let config = large_output_config(ProvidedToolExposure::Direct);
    let mut runtime = SynchronousRuntime::new(config.clone());
    let first_completion = runtime.start_turn(turn_id, "chart the data");
    let calls = vec![tool_call(call_id, "large_lookup", json!({}))];
    let direct_action = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [provided_action(json!({}))],
        )
        .only_action();
    runtime.apply(
        json!({
            "type": "tool_succeeded",
            "action_id": direct_action["action_id"],
            "call_id": direct_action["call_id"],
            "result": {"type": "success", "content": [
                {"type": "text", "text": "x".repeat(200)},
                {"type": "image", "data": "", "mimeType": "image/png", "_meta": {
                    "ai.mistral.agents/source": {"version": 1, "type": "uri", "uri": "upload://agents/chart"},
                }},
            ]},
        }),
        running(turn_id)
            .dispatch(filesystem_write(relative_path))
            .observe(serialized_observation(
                turn_id,
                call_id,
                "large_lookup",
                serialized.encode_utf16().count(),
            )),
    );
    let mut checkpoint = runtime.checkpoint_value();
    let source = "/turn/phase/batch/executions/0/pending/original_result/content/1/_meta/ai.mistral.agents~1source/version";
    *checkpoint
        .pointer_mut(source)
        .expect("the pending write holds the source image") = json!(2);

    // Do
    let checkpoint =
        crate::core::Checkpoint::load(&checkpoint.to_string()).expect("the checkpoint decodes");
    let error = HarnessSession::restore(config, checkpoint, 0).err();

    // Assert
    assert_eq!(
        error.as_deref(),
        Some(
            "pending large-output write result content: ai.mistral.agents/source must have the integer version 1"
        )
    );
}
