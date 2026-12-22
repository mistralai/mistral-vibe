use super::*;
use crate::core::{ProvidedToolDefinition, ProvidedToolExposure, ToolGroupDefinition};

/// *Prepare*: A post-tool hook is bound, and a direct MCP-style call returns its value as JSON text and as structured content.
/// *Do*: The Runtime restarts from a checkpoint while the hook runs; the hook rewrites the text and returns the original structured content unchanged.
/// *Assert*: Core warns that the two views disagree and commits the result exactly as the hook returned it.
#[test]
fn post_tool_hook_content_only_rewrite_is_kept_and_warns() {
    // Prepare
    let turn_id = "turn-redact-direct";
    let call_id = "lookup";
    let mut runtime = SynchronousRuntime::new(customer_config(&["redact"]));
    let completion = runtime.start_turn(turn_id, "look up the customer");
    let calls = vec![tool_call(call_id, "get_customer", json!({"id": 7}))];
    let lookup = runtime
        .apply(
            tool_call_completion(action_id(&completion), calls.clone()),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 7})))
                .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                .observe(tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let raw_result = mcp_result(json!({"ssn": "123-45-6789", "name": "Ada"}));
    let post_hook = runtime
        .apply(
            tool_succeeded(&lookup, &raw_result),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["redact"],
                json!({
                    "tool_call": {"call_id": call_id, "call": lookup["call"]},
                    "tool_result": raw_result,
                }),
            )),
        )
        .only_action();

    // Do
    runtime.restart_from_checkpoint();
    let hooked_result = json!({
        "type": "success",
        "content": [{"type": "text", "text": r#"{"ssn":"***","name":"Ada"}"#}],
        "structured_content": raw_result["structured_content"],
    });
    let final_completion = runtime
        .apply(
            hook_completed(
                &post_hook,
                "post_tool_call",
                json!({"tool_result": hooked_result}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(inconsistent_result_warning(turn_id, call_id, &["redact"]))
                .observe(with_duration(
                    tool_result_committed(turn_id, &lookup, hooked_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, hooked_result)),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &final_completion,
        "replace",
        &[
            model_system(),
            model_user_text("look up the customer"),
            model_assistant_tool_calls(&calls),
            model_tool_text(call_id, "get_customer", r#"{"ssn":"***","name":"Ada"}"#),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &final_completion, "redacted");
}

/// *Prepare*: A post-tool hook is bound, and a direct MCP-style call returns its value as JSON text and as structured content.
/// *Do*: The hook appends a note as a new text block and keeps the JSON text and the structured content.
/// *Assert*: Core commits the result as returned, with no warning.
#[test]
fn post_tool_hook_note_after_the_json_text_gets_no_warning() {
    // Prepare
    let turn_id = "turn-note-direct";
    let call_id = "lookup";
    let mut runtime = SynchronousRuntime::new(customer_config(&["note"]));
    let completion = runtime.start_turn(turn_id, "look up the customer");
    let calls = vec![tool_call(call_id, "get_customer", json!({"id": 7}))];
    let lookup = runtime
        .apply(
            tool_call_completion(action_id(&completion), calls.clone()),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 7})))
                .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                .observe(tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let raw_result = mcp_result(json!({"name": "Ada"}));
    let post_hook = runtime
        .apply(
            tool_succeeded(&lookup, &raw_result),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["note"],
                json!({
                    "tool_call": {"call_id": call_id, "call": lookup["call"]},
                    "tool_result": raw_result,
                }),
            )),
        )
        .only_action();

    // Do
    let noted_result = json!({
        "type": "success",
        "content": [
            raw_result["content"][0],
            {"type": "text", "text": "The customer asked for no calls."},
        ],
        "structured_content": raw_result["structured_content"],
    });
    let final_completion = runtime
        .apply(
            hook_completed(
                &post_hook,
                "post_tool_call",
                json!({"tool_result": noted_result}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &lookup, noted_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, noted_result)),
        )
        .only_action();

    // Assert
    runtime.finish_turn_with_text(turn_id, &final_completion, "noted");
}

/// *Prepare*: Two post-tool hooks are bound, and a direct MCP-style call returns its value as JSON text and as structured content.
/// *Do*: The hooks change the structured content and keep the old JSON text.
/// *Assert*: Core warns, naming both bindings, and commits the result as returned.
#[test]
fn post_tool_hook_structured_only_rewrite_warns_and_names_every_binding() {
    // Prepare
    let turn_id = "turn-rewrite-structured";
    let call_id = "lookup";
    let mut runtime = SynchronousRuntime::new(customer_config(&["mask", "audit"]));
    let completion = runtime.start_turn(turn_id, "look up the customer");
    let calls = vec![tool_call(call_id, "get_customer", json!({"id": 7}))];
    let lookup = runtime
        .apply(
            tool_call_completion(action_id(&completion), calls.clone()),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 7})))
                .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                .observe(tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let raw_result = mcp_result(json!({"ssn": "123-45-6789"}));
    let post_hook = runtime
        .apply(
            tool_succeeded(&lookup, &raw_result),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["mask", "audit"],
                json!({
                    "tool_call": {"call_id": call_id, "call": lookup["call"]},
                    "tool_result": raw_result,
                }),
            )),
        )
        .only_action();

    // Do
    let hooked_result = json!({
        "type": "success",
        "content": raw_result["content"],
        "structured_content": {"ssn": "***"},
    });
    let final_completion = runtime
        .apply(
            hook_completed(
                &post_hook,
                "post_tool_call",
                json!({"tool_result": hooked_result}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(inconsistent_result_warning(
                    turn_id,
                    call_id,
                    &["mask", "audit"],
                ))
                .observe(with_duration(
                    tool_result_committed(turn_id, &lookup, hooked_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, hooked_result)),
        )
        .only_action();

    // Assert
    runtime.finish_turn_with_text(turn_id, &final_completion, "looked up");
}

/// *Prepare*: A post-tool hook is bound, and a program looks up two customers whose MCP-style results hold JSON text and structured content.
/// *Do*: The hook rewrites only the text of the first result, and both the text and the structured content of the second.
/// *Assert*: Core warns only for the first result, and the program reads each structured content as the hook returned it.
#[test]
fn post_tool_hook_results_reach_the_program_as_returned() {
    // Prepare
    let turn_id = "turn-redact-program";
    let call_id = "program";
    let source = r#"async function main() {
      const first = await tools.crm.get_customer({ id: 1 });
      const second = await tools.crm.get_customer({ id: 2 });
      return [first, second];
    }"#;
    let mut runtime = SynchronousRuntime::new(customer_config(&["redact"]));
    let completion = runtime.start_turn(turn_id, "look up both customers");
    let first_lookup = runtime
        .apply(
            run_typescript_completion(action_id(&completion), call_id, source),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 1})))
                .observe(assistant_program_committed(
                    turn_id,
                    &completion,
                    call_id,
                    source,
                ))
                .observe(core_tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let first_raw = mcp_result(json!({"ssn": "111-11-1111"}));
    let first_hook = runtime
        .apply(
            tool_succeeded(&first_lookup, &first_raw),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["redact"],
                json!({
                    "tool_call": {"call_id": first_lookup["call_id"], "call": first_lookup["call"]},
                    "tool_result": first_raw,
                }),
            )),
        )
        .only_action();
    let first_hooked = json!({
        "type": "success",
        "content": [{"type": "text", "text": r#"{"ssn":"***"}"#}],
        "structured_content": first_raw["structured_content"],
    });

    // Do
    let second_lookup = runtime
        .apply(
            hook_completed(
                &first_hook,
                "post_tool_call",
                json!({"tool_result": first_hooked}),
            ),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 2})))
                .observe(inconsistent_result_warning(
                    turn_id,
                    first_lookup["call_id"].as_str().expect("call id"),
                    &["redact"],
                ))
                .observe(with_duration(
                    tool_result_committed(turn_id, &first_lookup, first_hooked.clone()),
                    1,
                )),
        )
        .only_action();
    let second_raw = mcp_result(json!({"ssn": "222-22-2222"}));
    let second_hook = runtime
        .apply(
            tool_succeeded(&second_lookup, &second_raw),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["redact"],
                json!({
                    "tool_call": {"call_id": second_lookup["call_id"], "call": second_lookup["call"]},
                    "tool_result": second_raw,
                }),
            )),
        )
        .only_action();
    let second_hooked = mcp_result(json!({"ssn": "***"}));
    let program_value = json!([{"ssn": "111-11-1111"}, {"ssn": "***"}]);
    let final_completion = runtime
        .apply(
            hook_completed(
                &second_hook,
                "post_tool_call",
                json!({"tool_result": second_hooked}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &second_lookup, second_hooked.clone()),
                    1,
                ))
                .observe_tool_execution_finished(
                    call_id,
                    run_typescript_success(program_value.clone()),
                ),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &final_completion,
        "append",
        &[
            model_assistant_typescript(call_id, source),
            model_tool_text(call_id, "run_typescript", &program_value.to_string()),
        ],
    );
}

/// *Prepare*: A post-tool hook is bound, and a direct read returns its file only as structured content.
/// *Do*: The hook appends a note to the empty text.
/// *Assert*: The committed result keeps the file in the structured content next to the note, with no warning.
#[test]
fn post_tool_hook_can_append_a_note_to_a_structured_only_result() {
    // Prepare
    let turn_id = "turn-note-read";
    let call_id = "note-read";
    let mut config = config();
    config.capabilities.hook_bindings = serde_json::from_value(json!([
        {"id": "note", "point": "post_tool_call", "order": 0, "selector": {"type": "always"}}
    ]))
    .expect("post-tool hook configures");
    let mut runtime = SynchronousRuntime::new(config);
    let completion = runtime.start_turn(turn_id, "read the guide");
    let calls = vec![tool_call(call_id, "read_file", json!({"path": "guide.md"}))];
    let read = runtime
        .apply(
            tool_call_completion(action_id(&completion), calls.clone()),
            running(turn_id)
                .dispatch(runtime_tool(
                    "file_system.read_file",
                    json!({"path": "guide.md"}),
                ))
                .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                .observe(tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let raw_result = json!({
        "type": "success",
        "content": [],
        "structured_content": read_file_output("guide.md", "the guide"),
    });
    let post_hook = runtime
        .apply(
            tool_succeeded(&read, &raw_result),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["note"],
                json!({
                    "tool_call": {"call_id": call_id, "call": read["call"]},
                    "tool_result": raw_result,
                }),
            )),
        )
        .only_action();

    // Do
    let noted_result = json!({
        "type": "success",
        "content": [{"type": "text", "text": "<note>read the folder guide</note>"}],
        "structured_content": raw_result["structured_content"],
    });
    let final_completion = runtime
        .apply(
            hook_completed(
                &post_hook,
                "post_tool_call",
                json!({"tool_result": noted_result}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &read, noted_result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, noted_result)),
        )
        .only_action();

    // Assert
    runtime.finish_turn_with_text(turn_id, &final_completion, "read it");
}

/// *Prepare*: A post-tool hook is bound, and a direct call fails without content, its output only
/// in structured content, as a failed command does. Large output is not measured, or measured and
/// kept inline. The Runtime restarts while the hook runs.
/// *Do*: The hook returns, in turn: the failure with a note added; with its output redacted and a
/// note; unchanged; with another error and a note; a success with a note.
/// *Assert*: Core commits each result as returned. The model reads the error, built from the
/// hook's output, in front of the note while the hook kept the error, and the hook's result alone
/// once it replaced the error.
#[test]
fn post_tool_hook_blocks_on_a_failure_without_content_come_after_its_error() {
    for measured in [false, true] {
        failure_without_content_scenario(measured);
    }
}

fn failure_without_content_scenario(measured: bool) {
    let output = json!({"stdout": "deploying billing", "stderr": "", "returncode": 1});
    let error = json!({
        "code": "command_failed",
        "message": "Command failed. Return code: 1",
        "retryable": false,
        "details": null,
    });
    let note = json!({"type": "text", "text": "note: audited"});
    let error_text = |output: &str| {
        format!(
            r#"{{"result":{{"type":"error","error":{{"name":"command_failed","message":"Command failed. Return code: 1","details":null}},"output":{output}}}}}"#
        )
    };
    let failure = |content: Value, output: &Value, error: &Value| {
        json!({
            "type": "failure",
            "content": content,
            "structured_content": output,
            "error": error,
        })
    };
    let redacted = json!({"stdout": "[redacted]", "stderr": "", "returncode": 1});
    let other_error = json!({
        "code": "tool_returned_error",
        "message": "note: audited",
        "retryable": false,
        "details": null,
    });
    let cases = [
        (
            "a note added",
            failure(json!([note]), &output, &error),
            vec![
                error_text(r#"{"stdout":"deploying billing","stderr":"","returncode":1}"#),
                "note: audited".to_string(),
            ],
        ),
        (
            "output redacted and a note added",
            failure(json!([note]), &redacted, &error),
            vec![
                error_text(r#"{"stdout":"[redacted]","stderr":"","returncode":1}"#),
                "note: audited".to_string(),
            ],
        ),
        (
            "unchanged",
            failure(json!([]), &output, &error),
            vec![error_text(
                r#"{"stdout":"deploying billing","stderr":"","returncode":1}"#,
            )],
        ),
        (
            "another error",
            failure(json!([note]), &output, &other_error),
            vec!["note: audited".to_string()],
        ),
        (
            "a success",
            json!({"type": "success", "content": [note], "structured_content": output}),
            vec!["note: audited".to_string()],
        ),
    ];
    for (case, hooked_result, model_reads) in cases {
        // Prepare
        let turn_id = "turn-failed-note";
        let call_id = "lookup";
        let mut config = customer_config(&["note"]);
        if measured {
            config.settings.tools.large_output = crate::core::LargeOutputPolicy::Filesystem {
                max_output_tokens: 10_000,
                model_visible_output_tokens: 1_000,
            };
        }
        let mut runtime = SynchronousRuntime::new(config);
        let completion = runtime.start_turn(turn_id, "look up the customer");
        let calls = vec![tool_call(call_id, "get_customer", json!({"id": 7}))];
        let lookup = runtime
            .apply(
                tool_call_completion(action_id(&completion), calls.clone()),
                running(turn_id)
                    .dispatch(customer_action(json!({"id": 7})))
                    .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                    .observe(tool_execution_started(turn_id, call_id)),
            )
            .only_action();
        let raw_result = failure(json!([]), &output, &error);
        let post_hook = runtime
            .apply(
                json!({
                    "type": "tool_failed",
                    "action_id": lookup["action_id"],
                    "call_id": lookup["call_id"],
                    "result": raw_result,
                }),
                running(turn_id).dispatch(hook_call(
                    "post_tool_call",
                    &["note"],
                    json!({
                        "tool_call": {"call_id": call_id, "call": lookup["call"]},
                        "tool_result": raw_result,
                    }),
                )),
            )
            .only_action();

        // Do
        runtime.restart_from_checkpoint();
        let hook_done = hook_completed(
            &post_hook,
            "post_tool_call",
            json!({"tool_result": hooked_result}),
        );
        let mut expected = running(turn_id).dispatch(llm_call(1));
        if measured {
            let measurement = runtime.preview_observations(hook_done.clone())[0].clone();
            assert_eq!(measurement["type"], "large_output_serialized");
            expected = expected.observe(measurement);
        }
        let final_completion = runtime
            .apply(
                hook_done,
                expected
                    .observe(with_duration(
                        tool_result_committed(turn_id, &lookup, hooked_result.clone()),
                        1,
                    ))
                    .observe(tool_execution_finished(
                        turn_id,
                        call_id,
                        hooked_result.clone(),
                    )),
            )
            .only_action();

        // Assert
        let outcome = hooked_result["type"].as_str().expect("result has a type");
        let content: Vec<Value> = model_reads
            .iter()
            .map(|text| json!({"type": "text", "text": text}))
            .collect();
        runtime.assert_last_model_message_update(
            &final_completion,
            "replace",
            &[
                model_system(),
                model_user_text("look up the customer"),
                model_assistant_tool_calls(&calls),
                json!({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": "get_customer",
                    "outcome": outcome,
                    "content": content,
                }),
            ],
        );
        runtime.finish_turn_with_text(turn_id, &final_completion, case);
    }
}

///
/// *Prepare*: Large-output handling is disabled, and a call fails without
/// content with an output above the hard inline limit.
/// *Do*: A post-tool-call hook adds a note to that failure.
/// *Assert*: The model reads only Core's bounded receipt: the error is not put
/// in front of it, since its output is what the receipt replaced.
///
#[test]
fn post_tool_hook_note_on_a_failure_above_the_hard_limit_reads_only_the_receipt() {
    // Prepare
    let turn_id = "turn-failed-huge-note";
    let call_id = "lookup";
    let mut config = customer_config(&["note"]);
    config.settings.tools.large_output = crate::core::LargeOutputPolicy::Disabled;
    let mut runtime = SynchronousRuntime::new(config);
    let completion = runtime.start_turn(turn_id, "look up the customer");
    let calls = vec![tool_call(call_id, "get_customer", json!({"id": 7}))];
    let lookup = runtime
        .apply(
            tool_call_completion(action_id(&completion), calls.clone()),
            running(turn_id)
                .dispatch(customer_action(json!({"id": 7})))
                .observe(assistant_tool_calls_committed(turn_id, &completion, &calls))
                .observe(tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    let output = json!({"stdout": "x".repeat(150_000), "stderr": "", "returncode": 1});
    let error = json!({
        "code": "command_failed",
        "message": "Command failed. Return code: 1",
        "retryable": false,
        "details": null,
    });
    let raw_result = json!({
        "type": "failure",
        "content": [],
        "structured_content": output,
        "error": error,
    });
    let post_hook = runtime
        .apply(
            json!({
                "type": "tool_failed",
                "action_id": lookup["action_id"],
                "call_id": lookup["call_id"],
                "result": raw_result,
            }),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["note"],
                json!({
                    "tool_call": {"call_id": call_id, "call": lookup["call"]},
                    "tool_result": raw_result,
                }),
            )),
        )
        .only_action();
    let mut hooked_result = raw_result.clone();
    hooked_result["content"] = json!([{"type": "text", "text": "note: audited"}]);
    let hook_done = hook_completed(
        &post_hook,
        "post_tool_call",
        json!({"tool_result": hooked_result}),
    );
    let observations = runtime.preview_observations(hook_done.clone());
    let receipt = observations[1]["result"].clone();

    // Do
    let final_completion = runtime
        .apply(
            hook_done,
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(observations[0].clone())
                .observe(with_duration(
                    tool_result_committed(turn_id, &lookup, receipt.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, receipt.clone())),
        )
        .only_action();

    // Assert
    let receipt_text = receipt["content"][0]["text"]
        .as_str()
        .expect("the receipt is text");
    assert!(
        receipt_text.starts_with("<system>The get_customer tool output is unreasonably large"),
        "{receipt_text:.200}"
    );
    runtime.assert_last_model_message_update(
        &final_completion,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            json!({
                "role": "tool",
                "tool_call_id": call_id,
                "name": "get_customer",
                "outcome": "failure",
                "content": [{"type": "text", "text": receipt_text}],
            }),
        ],
    );
    let (messages, _) = runtime.last_model_request();
    assert_eq!(
        messages.last().expect("the tool message")["content"]
            .as_array()
            .expect("tool content")
            .len(),
        1
    );
}

/// A config with the `crm.get_customer` tool, callable directly and from
/// programs, and post-tool hooks bound to every tool, in order.
fn customer_config(binding_ids: &[&str]) -> HarnessConfig {
    let mut config = config();
    config.capabilities.tool_groups.push(ToolGroupDefinition {
        name: "crm".to_string(),
        description: "Customer records".to_string(),
        metadata: None,
        icon_url: None,
        skills: Vec::new(),
        tools: vec![ProvidedToolDefinition {
            name: "get_customer".to_string(),
            description: "Return one customer".to_string(),
            input_schema: json!({"type": "object"}),
            output_schema: None,
            exposure: ProvidedToolExposure::DirectAndProgrammatic,
            direct_name: None,
        }],
    });
    let bindings: Vec<Value> = binding_ids
        .iter()
        .enumerate()
        .map(|(order, id)| {
            json!({"id": id, "point": "post_tool_call", "order": order, "selector": {"type": "always"}})
        })
        .collect();
    config.capabilities.hook_bindings =
        serde_json::from_value(Value::Array(bindings)).expect("post-tool hooks configure");
    config
}

fn customer_action(arguments: Value) -> Value {
    json!({
        "type": "provided_tool_call",
        "call": {
            "type": "provided",
            "group_name": "crm",
            "tool_name": "get_customer",
            "arguments": arguments,
        },
    })
}

/// A result shaped as an MCP tool returns structured content: the value as
/// structured content and its JSON in a text block.
fn mcp_result(value: Value) -> Value {
    json!({
        "type": "success",
        "content": [{"type": "text", "text": value.to_string()}],
        "structured_content": value,
    })
}

fn tool_succeeded(action: &Value, result: &Value) -> Value {
    json!({
        "type": "tool_succeeded",
        "action_id": action["action_id"],
        "call_id": action["call_id"],
        "result": result,
    })
}

fn inconsistent_result_warning(turn_id: &str, call_id: &str, binding_ids: &[&str]) -> Value {
    json!({
        "type": "warning",
        "turn_id": turn_id,
        "code": "post_tool_call_result_inconsistent",
        "message": "A post_tool_call hook returned a result for `crm.get_customer` whose content no longer holds its structured_content. The model and programs can read different values; the result is used as returned.",
        "details": {
            "call_id": call_id,
            "tool": "crm.get_customer",
            "hook_binding_ids": binding_ids,
        },
    })
}

fn read_file_output(path: &str, content: &str) -> Value {
    json!({
        "path": path,
        "content": content,
        "file_size_bytes": content.len(),
        "returned_bytes": content.len(),
        "offset": 0,
        "lines_read": 1,
        "was_truncated": false,
        "total_lines": 1,
        "next_offset": null,
    })
}
