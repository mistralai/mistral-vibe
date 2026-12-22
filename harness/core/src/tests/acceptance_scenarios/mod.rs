//! End-to-end acceptance sequences requested for the serialized Core boundary.
//! Each command is applied through a synchronous Runtime driver that consumes
//! every directive and asserts the complete observation list and turn state.

use super::*;

mod agents;
mod async_features;
mod builtin_features;
mod catalogs;
mod compaction;
mod completion_and_tools;
mod connector_skills;
mod context_input;
mod conversation;
mod embedded_images;
mod hooks;
mod image_input;
mod image_size;
mod instructions_support;
mod large_output;
mod model_wait;
mod output_type;
mod permissions;
mod post_tool_results;
mod pre_agent_hook_steering;
mod program_timing;
mod read_file_images;
mod recovery;
mod repeated_tool_failure;
mod rewind;
mod runtime_driver;
mod source_images;
mod steering;
mod text_tool_calls;
mod token_usage;
mod tool_argument_validation;
mod tool_duration;
mod turn_labels;
mod turn_lifecycle;

use runtime_driver::*;

/// The `token_usage` and `context_tokens` of Core inspection; `null` stands
/// for a field the inspection leaves out.
fn reported_usage(runtime: &SynchronousRuntime) -> Value {
    let inspection = runtime.inspection_value();
    json!({
        "token_usage": inspection.get("token_usage"),
        "context_tokens": inspection.get("context_tokens"),
    })
}

/// The `turn_token_usage` of Core inspection; `null` when the inspection
/// leaves it out.
fn reported_turn_usage(runtime: &SynchronousRuntime) -> Value {
    runtime
        .inspection_value()
        .get("turn_token_usage")
        .cloned()
        .unwrap_or(Value::Null)
}

/// The call list Core adds to a failed or interrupted `run_typescript`
/// result, from its entry lines.
fn program_call_summary(entries: &[&str]) -> String {
    let mut lines = vec!["Calls, in order:".to_string()];
    lines.extend(entries.iter().map(|entry| entry.to_string()));
    if entries.iter().any(|entry| entry.ends_with(": done")) {
        lines.push("Do not repeat done calls; continue with the rest.".to_string());
    }
    lines.join("\n")
}

fn text_completion(action: &Value, text: &str) -> Value {
    completion(action_id(action), json!([{"type": "text", "text": text}]))
}

fn text_tool_success(action: &Value, text: &str) -> Value {
    json!({
        "type": "tool_succeeded",
        "action_id": action["action_id"],
        "call_id": action["call_id"],
        "result": {
            "type": "success",
            "content": [{"type": "text", "text": text}],
        },
    })
}

fn structured_tool_success(action: &Value, structured_content: Value) -> Value {
    json!({
        "type": "tool_succeeded",
        "action_id": action["action_id"],
        "call_id": action["call_id"],
        "result": {
            "type": "success",
            "content": [],
            "structured_content": structured_content,
        },
    })
}

fn run_typescript_success(structured_content: Value) -> Value {
    json!({
        "type": "success",
        "content": [{
            "type": "text",
            "text": serde_json::to_string(&structured_content)
                .expect("run_typescript result serializes"),
        }],
        "structured_content": structured_content,
    })
}

/// Stands in for the V8 stack of an uncaught program error; see
/// `runtime_driver::without_program_error_stacks`.
const PROGRAM_ERROR_STACK: &str = "<stack>";

/// The `run_typescript` failure for an uncaught JavaScript error.
fn run_typescript_uncaught_error(name: &str, message: &str) -> Value {
    let error = json!({"name": name, "message": message, "stack": PROGRAM_ERROR_STACK});
    json!({
        "type": "failure",
        "content": [{"type": "text", "text": format!("run_typescript failed: {error}")}],
        "error": {"code": name, "message": message, "retryable": false, "details": null},
    })
}

fn file_read_success(action: &Value, content: &str) -> Value {
    structured_tool_success(
        action,
        json!({
            "path": action["call"]["arguments"]["path"],
            "content": content,
            "file_size_bytes": content.len(),
            "returned_bytes": content.len(),
            "offset": 0,
            "lines_read": 1,
            "was_truncated": false,
        }),
    )
}

fn hook_completed(action: &Value, hook: &str, output: Value) -> Value {
    json!({
        "type": "hook_completed",
        "action_id": action["action_id"],
        "result": {
            "hook": hook,
            "output": output,
        },
    })
}

fn turn_started(turn_id: &str, text: &str) -> Value {
    json!({
        "type": "turn_started",
        "turn_id": turn_id,
        "content": [{"type": "text", "text": text}],
    })
}

/// How the input the Turn's `pre_agent_turn` hook held ends, with the Turn's message as the hook
/// received it, `content`, and no held steering.
fn turn_input_settled(turn_id: &str, outcome: Value, content: Value) -> Value {
    json!({
        "type": "turn_input_settled",
        "turn_id": turn_id,
        "outcome": outcome,
        "content": content,
    })
}

/// The Turn's `pre_agent_turn` hook passed its input, the message `text`, on: Core keeps it from
/// now on.
fn turn_input_settled_committed(turn_id: &str, text: &str) -> Value {
    turn_input_settled(
        turn_id,
        json!({"type": "committed"}),
        json!([{"type": "text", "text": text}]),
    )
}

/// The Turn ended, by `cause`, while its `pre_agent_turn` hook held its input, the message
/// `text`: no model call read it.
fn turn_input_discarded(turn_id: &str, cause: &str, text: &str) -> Value {
    turn_input_settled(
        turn_id,
        json!({"type": "discarded", "cause": cause}),
        json!([{"type": "text", "text": text}]),
    )
}

/// `settled` with the steering the hook held with the Turn's message, in the order Core took it.
fn with_held_steering(mut settled: Value, steering: &[&str]) -> Value {
    settled["steering"] = steering
        .iter()
        .map(|text| json!([{"type": "text", "text": text}]))
        .collect();
    settled
}

fn turn_steered(turn_id: &str, text: &str) -> Value {
    json!({
        "type": "turn_steered",
        "turn_id": turn_id,
        "content": [{"type": "text", "text": text}],
    })
}

fn turn_steering_received(turn_id: &str, text: &str) -> Value {
    json!({
        "type": "turn_steering_received",
        "turn_id": turn_id,
        "content": [{"type": "text", "text": text}],
    })
}

fn assistant_text_committed(turn_id: &str, action: &Value, text: &str) -> Value {
    json!({
        "type": "assistant_message_committed",
        "turn_id": turn_id,
        "action_id": action_id(action),
        "candidate": text_candidate(text),
    })
}

fn text_candidate(text: &str) -> Value {
    json!({
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
        },
        "finish_reason": "stop",
        "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
    })
}

fn tool_calls_candidate(calls: &[Value]) -> Value {
    let content = calls
        .iter()
        .map(|call| {
            let raw = call["arguments_json"]
                .as_str()
                .expect("tool call has serialized arguments");
            json!({
                "type": "tool_call",
                "id": call["id"],
                "name": call["name"],
                "arguments": {
                    "type": "json",
                    "raw": raw,
                    "value": serde_json::from_str::<Value>(raw).expect("tool call arguments are JSON"),
                },
            })
        })
        .collect::<Vec<_>>();
    json!({
        "message": {"role": "assistant", "content": content},
        "finish_reason": "tool_call",
        "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
    })
}

fn assistant_tool_calls_committed(turn_id: &str, action: &Value, calls: &[Value]) -> Value {
    json!({
        "type": "assistant_message_committed",
        "turn_id": turn_id,
        "action_id": action_id(action),
        "candidate": tool_calls_candidate(calls),
    })
}

fn assistant_program_committed(
    turn_id: &str,
    action: &Value,
    call_id: &str,
    source: &str,
) -> Value {
    assistant_tool_calls_committed(
        turn_id,
        action,
        &[tool_call(
            call_id,
            "run_typescript",
            json!({"code": source}),
        )],
    )
}

fn tool_result_committed(turn_id: &str, action: &Value, result: Value) -> Value {
    json!({
        "type": "tool_result_committed",
        "turn_id": turn_id,
        "action_id": action_id(action),
        "call_id": action["call_id"],
        "call": action["call"],
        "result": result,
    })
}

/// `observation` for a tool that ran for `duration_ms`.
fn with_duration(mut observation: Value, duration_ms: u64) -> Value {
    observation["duration_ms"] = json!(duration_ms);
    observation
}

fn tool_execution_started(turn_id: &str, call_id: &str) -> Value {
    json!({
        "type": "tool_execution_started",
        "turn_id": turn_id,
        "call_id": call_id,
    })
}

/// A model tool call that Core runs itself (`run_typescript`, `search_tool_functions`).
fn core_tool_execution_started(turn_id: &str, call_id: &str) -> Value {
    json!({
        "type": "tool_execution_started",
        "turn_id": turn_id,
        "call_id": call_id,
        "executed_by_core": true,
    })
}

fn tool_execution_finished(turn_id: &str, call_id: &str, result: Value) -> Value {
    json!({
        "type": "tool_execution_finished",
        "turn_id": turn_id,
        "call_id": call_id,
        "result": result,
    })
}

fn notification_received(turn_id: &str, notification: Value) -> Value {
    json!({
        "type": "notification_received",
        "turn_id": turn_id,
        "notification": notification,
    })
}

fn notification_delivered(turn_id: &str, notification: Value) -> Value {
    json!({
        "type": "notification_delivered",
        "turn_id": turn_id,
        "notification": notification,
    })
}

fn observed_notification(command: &Value) -> Value {
    let mut notification = command["notification"].clone();
    if notification["content"] == json!([]) {
        notification
            .as_object_mut()
            .expect("notification is an object")
            .remove("content");
    }
    notification
}

fn turn_completed(turn_id: &str, text: &str) -> Value {
    json!({
        "type": "turn_completed",
        "turn_id": turn_id,
        "output": [{"type": "text", "text": text}],
    })
}

fn turn_completed_at_iteration_limit(turn_id: &str, output: Vec<Value>) -> Value {
    json!({
        "type": "turn_completed",
        "turn_id": turn_id,
        "output": output,
        "stop_reason": "iteration_limit",
    })
}

fn turn_completed_at_output_limit(turn_id: &str, text: &str) -> Value {
    json!({
        "type": "turn_completed",
        "turn_id": turn_id,
        "output": [{"type": "text", "text": text}],
        "stop_reason": "output_limit",
    })
}

fn turn_completed_skipped(turn_id: &str, reason: Vec<Value>) -> Value {
    json!({
        "type": "turn_completed",
        "turn_id": turn_id,
        "output": reason,
        "stop_reason": "skipped",
    })
}

fn model_user_text(text: &str) -> Value {
    json!({
        "role": "user",
        "content": [{"type": "text", "text": text}],
    })
}

fn model_context_text(text: &str) -> Value {
    json!({
        "role": "user",
        "content": [{"type": "text", "text": text}],
        "context": true,
    })
}

fn model_system() -> Value {
    json!({"role": "system"})
}

fn model_assistant_text(text: &str) -> Value {
    json!({
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
    })
}

fn model_assistant_tool_calls(calls: &[Value]) -> Value {
    tool_calls_candidate(calls)["message"].clone()
}

fn model_assistant_typescript(call_id: &str, source: &str) -> Value {
    model_assistant_tool_calls(&[tool_call(
        call_id,
        "run_typescript",
        json!({"code": source}),
    )])
}

fn agent_completion_candidate_discarded(turn_id: &str, action: &Value, cause: &str) -> Value {
    json!({
        "type": "agent_completion_candidate_discarded",
        "turn_id": turn_id,
        "action_id": action_id(action),
        "cause": {"type": cause},
    })
}

fn turn_interrupted(turn_id: &str, reason: &str) -> Value {
    json!({
        "type": "turn_interrupted",
        "turn_id": turn_id,
        "reason": reason,
    })
}

fn action_abandoned(turn_id: &str, action: &Value, cause: &str) -> Value {
    json!({
        "type": "action_abandoned",
        "turn_id": turn_id,
        "action_id": action_id(action),
        "cause": cause,
    })
}

fn model_tool_text(call_id: &str, name: &str, text: &str) -> Value {
    json!({
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "outcome": "success",
        "content": [{"type": "text", "text": text}],
    })
}

fn model_tool(call_id: &str, name: &str) -> Value {
    json!({
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "outcome": "success",
    })
}

fn model_invalid_tool_call(call_id: &str, name: &str, reason: &str) -> Value {
    json!({
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "outcome": "failure",
        "content": [{
            "type": "text",
            "text": json!({
                "result": {
                    "type": "error",
                    "error": {
                        "name": "InvalidToolCall",
                        "message": reason,
                    },
                },
            }).to_string(),
        }],
    })
}

fn invalid_tool_call_result(reason: &str) -> Value {
    json!({
        "type": "failure",
        "content": [{
            "type": "text",
            "text": json!({
                "result": {
                    "type": "error",
                    "error": {
                        "name": "InvalidToolCall",
                        "message": reason,
                    },
                },
            }).to_string(),
        }],
        "error": {
            "code": "invalid_tool_call",
            "message": reason,
            "retryable": false,
            "details": null,
        },
    })
}

fn model_notifications(commands: &[&Value]) -> Value {
    let content = commands
        .iter()
        .map(|command| {
            let notification = &command["notification"];
            let summary = json!({
                "id": notification["id"],
                "source": notification["source"],
                "level": notification["level"],
                "message": notification["message"],
            });
            json!({
                "type": "text",
                "text": format!("Runtime notification:\n{summary}"),
            })
        })
        .collect::<Vec<_>>();
    json!({"role": "user", "content": content})
}
