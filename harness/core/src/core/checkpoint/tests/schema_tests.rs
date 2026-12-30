use serde_json::{Value, json};

use super::cases::*;
use crate::core::checkpoint::{
    Checkpoint, checkpoint_requires_newer_reader, checkpoint_requires_newer_reader_from,
};
use crate::core::testing::config;

#[test]
fn decode_rejects_an_unsupported_version_before_reading_its_payload() {
    let checkpoint = json!({
        "checkpoint_version": 4,
        "future_state": { "layout": "does-not-match-v1" }
    });

    let error = Checkpoint::load(&checkpoint.to_string()).unwrap_err();

    assert_eq!(error, "unsupported session checkpoint version 4");
}

#[test]
fn a_checkpoint_read_from_a_reader_gets_the_answer_of_the_same_text() {
    // Prepare
    let state = crate::core::initial_state(config()).unwrap();
    let written = serde_json::to_value(Checkpoint::capture(&state).unwrap()).unwrap();
    let written_version = written["checkpoint_version"].as_u64().unwrap();
    let with_version = |version: &str| {
        let mut checkpoint = written.clone();
        checkpoint["checkpoint_version"] = json!("VERSION");
        checkpoint.to_string().replace("\"VERSION\"", version)
    };
    let newer = (written_version + 1).to_string();
    let texts = [
        written.to_string(),
        with_version(&newer),
        with_version("0"),
        with_version("18446744073709551616"),
        with_version("\"2\""),
        "{not json".to_string(),
        format!("{} trailing", with_version(&newer)),
    ];

    // Do
    let answers: Vec<_> = texts
        .iter()
        .map(|text| checkpoint_requires_newer_reader_from(text.as_bytes()).unwrap())
        .collect();

    // Assert
    let whole: Vec<_> = texts
        .iter()
        .map(|text| checkpoint_requires_newer_reader(text))
        .collect();
    assert_eq!(answers[..6], whole[..6]);
    assert_eq!(answers[6], None);
}

struct FailingReader;

impl std::io::Read for FailingReader {
    fn read(&mut self, _: &mut [u8]) -> std::io::Result<usize> {
        Err(std::io::ErrorKind::TimedOut.into())
    }
}

#[test]
fn a_checkpoint_whose_reader_fails_is_an_error_not_an_older_checkpoint() {
    let answer = checkpoint_requires_newer_reader_from(FailingReader);

    assert_eq!(answer.unwrap_err().kind(), std::io::ErrorKind::TimedOut);
}

#[test]
fn only_a_version_newer_than_core_writes_requires_a_newer_reader() {
    // Prepare
    let state = crate::core::initial_state(config()).unwrap();
    let written = serde_json::to_value(Checkpoint::capture(&state).unwrap()).unwrap();
    let written_version = written["checkpoint_version"].as_u64().unwrap();
    // The version as raw JSON text, so it can be one no `u64` holds.
    let with_version = |version: &str| {
        let mut checkpoint = written.clone();
        checkpoint["checkpoint_version"] = json!("VERSION");
        checkpoint.to_string().replace("\"VERSION\"", version)
    };
    let newer = (written_version + 1).to_string();

    // Do
    let answers = [
        checkpoint_requires_newer_reader(&written.to_string()),
        checkpoint_requires_newer_reader(&with_version(&newer)),
        checkpoint_requires_newer_reader(&with_version("0")),
        checkpoint_requires_newer_reader(&with_version("18446744073709551616")),
        checkpoint_requires_newer_reader(&with_version("\"2\"")),
        checkpoint_requires_newer_reader("{not json"),
    ];

    // Assert
    assert_eq!(
        answers,
        [None, Some(written_version + 1), None, None, None, None]
    );
    assert!(Checkpoint::load(&written.to_string()).is_ok());
    assert_eq!(
        Checkpoint::load(&with_version(&newer)).unwrap_err(),
        format!(
            "unsupported session checkpoint version {}",
            written_version + 1
        )
    );
}

#[test]
fn restore_rejects_duplicate_notification_identities_across_the_wire_boundary() {
    let mut checkpoint = checkpoint_with_turn(json!({ "type": "idle" }));
    checkpoint["notifications"] = json!([
        {
            "type": "pending",
            "notification": {
                "id": "notification-1",
                "source": {
                    "type": "async_tool",
                    "call_id": "call-1",
                    "status": "completed"
                },
                "level": "info",
                "message": "done"
            }
        },
        { "type": "received", "id": "notification-1" }
    ]);

    let decoded = Checkpoint::load(&checkpoint.to_string()).unwrap();
    let error = decoded.restore(config()).unwrap_err();

    assert!(error.contains("duplicate notification ID"));
}

#[test]
fn decode_keeps_unknown_root_fields_and_writes_them_back() {
    let mut checkpoint = checkpoint_with_turn(json!({ "type": "idle" }));
    checkpoint["future_state"] = json!({ "layout": "written-by-a-newer-build" });

    let decoded = Checkpoint::load(&checkpoint.to_string()).unwrap();
    let encoded = serde_json::to_value(decoded).unwrap();

    assert_eq!(
        encoded["future_state"],
        json!({ "layout": "written-by-a-newer-build" })
    );
}

#[test]
fn decode_keeps_unknown_fields_on_completion_candidates_and_notifications_and_writes_them_back() {
    let mut candidate = active_candidate_checkpoint();
    candidate["turn"]["phase"]["pending"]["candidate"]["future"] = json!(true);
    let mut token_usage = active_candidate_checkpoint();
    token_usage["turn"]["phase"]["pending"]["candidate"]["usage"] = json!({
        "input_tokens": 1,
        "output_tokens": 2,
        "total_tokens": 3,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "future": true
    });

    let mut notification = checkpoint_with_turn(json!({ "type": "idle" }));
    notification["pending_input"] = json!([{
        "type": "notification",
        "notification": {
            "id": "notification-1",
            "source": {
                "type": "async_tool",
                "call_id": "call-1",
                "status": "completed"
            },
            "level": "info",
            "message": "done",
            "future": true
        }
    }]);
    let mut notification_source = notification.clone();
    notification_source["pending_input"][0]["notification"]["source"]["future"] = json!(true);

    let mut agent_result = notification.clone();
    agent_result["pending_input"][0]["notification"]["source"] = json!({
        "type": "agent_result",
        "sender_agent_path": "/root/worker",
        "termination": {
            "outcome": "completed",
            "output": "done",
            "stop_reason": "iteration_limit",
            "future": true
        },
        "future": true
    });
    let mut agent_failure = notification.clone();
    agent_failure["pending_input"][0]["notification"]["source"] = json!({
        "type": "agent_result",
        "sender_agent_path": "/root/worker",
        "termination": {
            "outcome": "failed",
            "error": { "message": "boom", "details": null, "future": true },
            "future": true
        }
    });
    let mut raw_stop_reason = notification.clone();
    raw_stop_reason["pending_input"][0]["notification"]["source"] = json!({
        "type": "agent_result",
        "sender_agent_path": "/root/worker",
        "termination": {
            "outcome": "completed",
            "output": "done",
            "stop_reason": "future_reason"
        }
    });

    // The candidate fixtures carry no model context, so they load and write back without a restore.
    for (label, checkpoint) in [
        ("completion candidate", candidate),
        ("completion token usage", token_usage),
    ] {
        let loaded = Checkpoint::load(&checkpoint.to_string())
            .unwrap_or_else(|error| panic!("{label} rejected an unknown field: {error:?}"));
        assert_eq!(
            serde_json::to_value(&loaded).unwrap(),
            checkpoint,
            "{label} does not write its unknown field back"
        );
    }

    for (label, checkpoint) in [
        ("notification", notification),
        ("notification source", notification_source),
        ("agent result", agent_result),
        ("agent result error", agent_failure),
        ("raw stop reason", raw_stop_reason),
    ] {
        let loaded = Checkpoint::load(&checkpoint.to_string())
            .unwrap_or_else(|error| panic!("{label} rejected an unknown field: {error:?}"));
        let restored = loaded
            .restore(config())
            .unwrap_or_else(|error| panic!("{label} does not restore: {error:?}"));
        assert_eq!(
            serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
            checkpoint,
            "{label} does not write its unknown field back"
        );
    }
}

#[test]
fn decode_restores_a_pre_change_notification_checkpoint_unchanged() {
    // An old checkpoint: no unknown fields anywhere, and a legacy agent-message `kind`
    // that is read but never written back.
    let mut checkpoint = checkpoint_with_turn(json!({ "type": "idle" }));
    checkpoint["pending_input"] = json!([
        {
            "type": "notification",
            "notification": {
                "id": "notification-1",
                "source": {
                    "type": "agent_message",
                    "sender_agent_path": "/root/worker",
                    "kind": "message"
                },
                "level": "info",
                "message": "hello",
                "content": [{ "type": "text", "text": "hello" }]
            }
        },
        {
            "type": "notification",
            "notification": {
                "id": "notification-2",
                "source": {
                    "type": "agent_result",
                    "sender_agent_path": "/root/worker",
                    "termination": { "outcome": "completed", "output": "done", "stop_reason": "output_limit" }
                },
                "level": "warning",
                "message": "finished"
            }
        },
        {
            "type": "notification",
            "notification": {
                "id": "notification-3",
                "source": {
                    "type": "agent_result",
                    "sender_agent_path": "/root/worker",
                    "termination": {
                        "outcome": "failed",
                        "error": { "message": "boom", "code": "E1", "details": {} }
                    }
                },
                "level": "error",
                "message": "failed"
            }
        }
    ]);
    let mut expected = checkpoint.clone();
    expected["pending_input"][0]["notification"]["source"]
        .as_object_mut()
        .unwrap()
        .remove("kind");

    let loaded = Checkpoint::load(&checkpoint.to_string()).expect("the old checkpoint loads");
    let restored = loaded
        .restore(config())
        .expect("the old checkpoint restores");
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
        expected
    );
}

#[test]
fn decode_keeps_unknown_fields_on_a_content_block_and_its_annotations_and_writes_them_back() {
    let mut checkpoint = checkpoint_with_turn(json!({ "type": "idle" }));
    checkpoint["pending_input"] = json!([
        {
            "type": "notification",
            "notification": {
                "id": "notification-1",
                "source": {
                    "type": "agent_message",
                    "sender_agent_path": "/root/worker",
                    "kind": "message"
                },
                "level": "info",
                "message": "hello",
                "content": [{
                    "type": "text",
                    "text": "hello",
                    "priority_hint": { "rank": 2 },
                    "annotations": { "audience": ["user"], "future": true }
                }]
            }
        }
    ]);
    let mut expected = checkpoint.clone();
    expected["pending_input"][0]["notification"]["source"]
        .as_object_mut()
        .unwrap()
        .remove("kind");

    let loaded = Checkpoint::load(&checkpoint.to_string()).expect("the checkpoint loads");
    let restored = loaded.restore(config()).expect("the checkpoint restores");
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
        expected
    );
}

#[test]
fn decode_keeps_unknown_fields_on_converted_nested_objects_and_writes_them_back() {
    let tool = restorable_active_tool_checkpoint();
    let mut external_call = tool.clone();
    external_call["turn"]["phase"]["batch"]["executions"][0]["call"]["future"] = json!(true);
    let mut tool_result = tool;
    tool_result["turn"]["phase"]["batch"]["executions"][0]["result"]["future"] = json!(true);
    let mut protocol_error = restorable_active_tool_checkpoint();
    protocol_error["turn"]["phase"]["batch"]["executions"][0]["result"] = json!({
        "type": "failure",
        "content": [],
        "error": {
            "code": "tool_failed",
            "message": "failed",
            "retryable": false,
            "details": {},
            "future": true
        }
    });
    let mut function = restorable_pending_program_checkpoint();
    function["turn"]["phase"]["batch"]["executions"][0]["execution"]["operations"][0]["function"]
        ["future"] = json!(true);

    for (label, checkpoint) in [
        ("external call", external_call),
        ("tool result", tool_result),
        ("protocol error", protocol_error),
        ("program function", function),
    ] {
        let loaded = Checkpoint::load(&checkpoint.to_string())
            .unwrap_or_else(|error| panic!("{label} rejected an unknown field: {error:?}"));
        let restored = loaded.restore(config()).expect("the checkpoint restores");
        assert_eq!(
            serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
            checkpoint,
            "{label} does not write its unknown field back"
        );
    }
}

#[test]
fn decode_uses_standard_mcp_content_field_names_and_extension_tolerance() {
    let mut checkpoint = checkpoint_with_turn(json!({ "type": "idle" }));
    checkpoint["context"]["messages"] = json!([{
        "message": {
            "role": "user",
            "content": [{
                "type": "image",
                "data": "aW1hZ2U=",
                "mimeType": "image/png",
                "annotations": {
                    "audience": ["user"],
                    "lastModified": "2026-08-11T00:00:00Z",
                    "future": true
                },
                "future": true
            }]
        },
        "source": "history"
    }]);

    let decoded = Checkpoint::load(&checkpoint.to_string()).unwrap();
    let encoded = serde_json::to_value(decoded).unwrap();

    assert_eq!(
        encoded["context"]["messages"][0]["message"]["content"][0]["mimeType"],
        "image/png"
    );
    assert_eq!(
        encoded["context"]["messages"][0]["message"]["content"][0]["future"],
        true
    );
    assert_eq!(
        encoded["context"]["messages"][0]["message"]["content"][0]["annotations"]["future"],
        true
    );
}

#[test]
fn decode_keeps_unknown_fields_on_messages_and_their_parts_and_writes_them_back() {
    let mut message_envelope = checkpoint_with_turn(json!({ "type": "idle" }));
    message_envelope["context"]["messages"] = json!([{
        "message": {
            "role": "user",
            "content": [{ "type": "text", "text": "hello" }],
            "future": true
        },
        "source": "history",
        "turn_index": 0
    }]);

    let mut assistant_arguments = checkpoint_with_turn(json!({ "type": "idle" }));
    assistant_arguments["context"]["messages"] = json!([{
        "message": {
            "role": "assistant",
            "content": [{
                "type": "tool_call",
                "id": "call-1",
                "name": "lookup",
                "arguments": {
                    "type": "json",
                    "raw": "{}",
                    "value": {},
                    "future": true
                }
            }]
        },
        "source": "history",
        "turn_index": 0
    }]);

    for (label, checkpoint) in [
        ("message", message_envelope),
        ("assistant tool arguments", assistant_arguments),
    ] {
        let loaded = Checkpoint::load(&checkpoint.to_string())
            .unwrap_or_else(|error| panic!("{label} rejected an unknown field: {error:?}"));
        let restored = loaded.restore(config()).expect("the checkpoint restores");
        assert_eq!(
            serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
            checkpoint,
            "{label} does not write its unknown field back"
        );
    }
}

#[test]
fn decode_rejects_unknown_nested_discriminants() {
    let mut content = checkpoint_with_turn(json!({ "type": "idle" }));
    content["context"]["messages"] = json!([{
        "message": {
            "role": "user",
            "content": [{ "type": "future_content", "value": true }]
        },
        "source": "history"
    }]);

    let mut external_call = active_tool_checkpoint();
    external_call["turn"]["phase"]["batch"]["executions"][0]["call"]["type"] = json!("future_tool");

    let mut notification = checkpoint_with_turn(json!({ "type": "idle" }));
    notification["notifications"] = json!([{
        "type": "pending",
        "notification": {
            "id": "notification-1",
            "source": { "type": "future_source" },
            "level": "info",
            "message": "done"
        }
    }]);

    let mut assistant_part = checkpoint_with_turn(json!({ "type": "idle" }));
    assistant_part["context"]["messages"] = json!([{
        "message": {
            "role": "assistant",
            "content": [{ "type": "future_assistant_part", "value": true }]
        },
        "source": "history"
    }]);

    let mut tool_arguments = checkpoint_with_turn(json!({ "type": "idle" }));
    tool_arguments["context"]["messages"] = json!([{
        "message": {
            "role": "assistant",
            "content": [{
                "type": "tool_call",
                "id": "call-1",
                "name": "tool",
                "arguments": { "type": "future_arguments" }
            }]
        },
        "source": "history"
    }]);

    for (label, checkpoint) in [
        ("content block", content),
        ("external tool", external_call),
        ("notification source", notification),
        ("assistant part", assistant_part),
        ("tool arguments", tool_arguments),
    ] {
        assert!(
            Checkpoint::load(&checkpoint.to_string()).is_err(),
            "{label} accepted a non-V1 representation"
        );
    }
}

#[test]
fn decode_keeps_json_payloads_and_meta_maps_open() {
    let mut checkpoint = restorable_pending_program_checkpoint();
    checkpoint["context"]["messages"] = json!([{
        "message": {
            "role": "user",
            "content": [{
                "type": "text",
                "text": "hello",
                "_meta": {
                    "vendor_extension": { "nested": [1, true, null] }
                }
            }]
        },
        "source": "history"
    }]);
    checkpoint["turn"]["phase"]["batch"]["executions"][0]["execution"]["operations"][0]["function"]
        ["arguments"] = json!({
        "arbitrary": { "nested": [1, true, null] }
    });

    Checkpoint::load(&checkpoint.to_string()).unwrap();

    let mut tool_result = active_tool_checkpoint();
    tool_result["turn"]["phase"]["batch"]["executions"][0]["result"]["_meta"] =
        json!({ "vendor_extension": { "nested": [1, true, null] } });
    tool_result["turn"]["phase"]["batch"]["executions"][0]["result"]["structured_content"] =
        json!({ "arbitrary": { "nested": [1, true, null] } });

    Checkpoint::load(&tool_result.to_string()).unwrap();
}

#[test]
fn tool_result_checkpoint_distinguishes_absent_and_null_structured_content() {
    let absent = restorable_active_tool_checkpoint();
    let decoded_absent = Checkpoint::load(&absent.to_string()).unwrap();
    let encoded_absent = serde_json::to_value(&decoded_absent).unwrap();
    assert!(
        encoded_absent["turn"]["phase"]["batch"]["executions"][0]["result"]
            .get("structured_content")
            .is_none()
    );
    let restored_absent = decoded_absent.restore(config()).unwrap();
    let recaptured_absent = Checkpoint::capture(&restored_absent).unwrap();
    assert!(
        serde_json::to_value(recaptured_absent).unwrap()["turn"]["phase"]["batch"]["executions"][0]
            ["result"]
            .get("structured_content")
            .is_none()
    );

    let mut explicit_null = absent;
    explicit_null["turn"]["phase"]["batch"]["executions"][0]["result"]["structured_content"] =
        Value::Null;
    let decoded_null = Checkpoint::load(&explicit_null.to_string()).unwrap();
    let encoded_null = serde_json::to_value(&decoded_null).unwrap();
    assert_eq!(
        encoded_null["turn"]["phase"]["batch"]["executions"][0]["result"]["structured_content"],
        Value::Null
    );
    let restored_null = decoded_null.restore(config()).unwrap();
    let recaptured_null = Checkpoint::capture(&restored_null).unwrap();
    assert_eq!(
        serde_json::to_value(recaptured_null).unwrap()["turn"]["phase"]["batch"]["executions"][0]["result"]
            ["structured_content"],
        Value::Null
    );
}

#[test]
fn decode_rejects_duplicate_fields_inside_owned_union_leaves() {
    let checkpoint = r#"{
        "checkpoint_version": 1,
        "compaction_count": 0,
        "context": {
            "messages": [{
                "message": {
                    "role": "assistant",
                    "content": [{
                        "type": "text",
                        "text": "first",
                        "text": "second"
                    }]
                },
                "source": "history"
            }]
        },
        "turn": { "type": "idle" },
        "notifications": []
    }"#;

    assert!(Checkpoint::load(checkpoint).is_err());
}

#[test]
fn checkpoint_round_trips_every_rich_content_shape_without_semantic_loss() {
    let mut checkpoint = checkpoint_with_turn(json!({ "type": "idle" }));
    checkpoint["context"]["messages"] = json!([
        {
            "message": {
                "role": "user",
                "content": rich_content()
            },
            "source": "history",
            "turn_index": 0
        },
        {
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "reasoning",
                        "content": [
                            { "type": "text", "text": "thinking" },
                            { "type": "summary", "text": "summary" },
                            { "type": "redacted", "data": "cmVkYWN0ZWQ=" }
                        ],
                        "_meta": { "provider": { "trace": [1, true, null] } }
                    },
                    {
                        "type": "tool_call",
                        "id": "call-1",
                        "name": "lookup",
                        "arguments": {
                            "type": "json",
                            "raw": "{\"query\":\"rust\"}",
                            "value": { "query": "rust" }
                        },
                        "_meta": { "provider": { "opaque": true } }
                    },
                    { "type": "text", "text": "working" }
                ]
            },
            "source": "injection",
            "turn_index": 0
        },
        {
            "message": {
                "role": "tool",
                "tool_call_id": "call-1",
                "name": "lookup",
                "outcome": "success",
                "content": [{ "type": "text", "text": "done" }],
                "_meta": { "client": { "request_id": "request-1" } }
            },
            "source": "history",
            "turn_index": 0
        }
    ]);

    let decoded = Checkpoint::load(&checkpoint.to_string()).unwrap();
    assert_eq!(serde_json::to_value(&decoded).unwrap(), checkpoint);

    let restored = decoded.restore(config()).unwrap();
    let recaptured = Checkpoint::capture(&restored).unwrap();
    assert_eq!(serde_json::to_value(recaptured).unwrap(), checkpoint);
}

#[test]
fn decode_rejects_resource_contents_without_a_payload() {
    let mut checkpoint = checkpoint_with_turn(json!({ "type": "idle" }));
    checkpoint["context"]["messages"] = json!([{
        "message": {
            "role": "user",
            "content": [{
                "type": "resource",
                "resource": {
                    "uri": "resource://missing-payload"
                }
            }]
        },
        "source": "history"
    }]);

    assert!(Checkpoint::load(&checkpoint.to_string()).is_err());
}

#[test]
fn restore_rejects_completion_candidates_that_core_cannot_create() {
    let base = restorable_active_candidate_checkpoint();

    let mut empty = base.clone();
    empty["turn"]["phase"]["pending"]["candidate"]["message"]["content"] = json!([]);

    let mut tool_finish_without_call = base.clone();
    tool_finish_without_call["turn"]["phase"]["pending"]["candidate"]["finish_reason"] =
        json!("tool_call");

    let mut call_with_stop = base.clone();
    call_with_stop["turn"]["phase"]["pending"]["candidate"]["message"]["content"] =
        json!([valid_candidate_tool_call("call-1")]);

    let mut duplicate_calls = base.clone();
    duplicate_calls["turn"]["phase"]["pending"]["candidate"]["message"]["content"] = json!([
        valid_candidate_tool_call("call-1"),
        valid_candidate_tool_call("call-1")
    ]);
    duplicate_calls["turn"]["phase"]["pending"]["candidate"]["finish_reason"] = json!("tool_call");

    let mut mismatched_json = base.clone();
    mismatched_json["turn"]["phase"]["pending"]["candidate"]["message"]["content"] = json!([{
        "type": "tool_call",
        "id": "call-1",
        "name": "lookup",
        "arguments": {
            "type": "json",
            "raw": "{\"query\":\"rust\"}",
            "value": { "query": "typescript" }
        }
    }]);
    mismatched_json["turn"]["phase"]["pending"]["candidate"]["finish_reason"] = json!("tool_call");

    let mut valid_marked_invalid = base.clone();
    valid_marked_invalid["turn"]["phase"]["pending"]["candidate"]["message"]["content"] = json!([{
        "type": "tool_call",
        "id": "call-1",
        "name": "lookup",
        "arguments": {
            "type": "invalid_json",
            "raw": "{}",
            "error": "expected invalid JSON"
        }
    }]);
    valid_marked_invalid["turn"]["phase"]["pending"]["candidate"]["finish_reason"] =
        json!("tool_call");

    let mut invalid_usage = base.clone();
    invalid_usage["turn"]["phase"]["pending"]["candidate"]["usage"] = json!({
        "input_tokens": 1,
        "output_tokens": 2,
        "total_tokens": 4
    });

    let mut invalid_cached_usage = base;
    invalid_cached_usage["turn"]["phase"]["pending"]["candidate"]["usage"] = json!({
        "input_tokens": 1,
        "output_tokens": 2,
        "total_tokens": 3,
        "cached_input_tokens": 2
    });

    for (label, checkpoint) in [
        ("empty assistant message", empty),
        ("tool finish without call", tool_finish_without_call),
        ("tool call with stop finish", call_with_stop),
        ("duplicate tool calls", duplicate_calls),
        ("mismatched parsed arguments", mismatched_json),
        ("valid JSON marked invalid", valid_marked_invalid),
        ("inconsistent token usage", invalid_usage),
        ("cached usage exceeding input", invalid_cached_usage),
    ] {
        let checkpoint = Checkpoint::load(&checkpoint.to_string()).unwrap();
        assert!(
            checkpoint.restore(config()).is_err(),
            "restored invalid candidate: {label}"
        );
    }
}

///
/// *Prepare*: A checkpoint contains a pending completion candidate with reasoning and no visible content or tool call.
/// *Do*: Decode, restore, and recapture the checkpoint.
/// *Assert*: The reasoning-only candidate survives without semantic changes.
///
#[test]
fn checkpoint_round_trips_a_reasoning_only_completion_candidate() {
    // Prepare
    let mut checkpoint = restorable_active_candidate_checkpoint();
    checkpoint["turn"]["phase"]["pending"]["candidate"]["message"]["content"] = json!([{
        "type": "reasoning",
        "content": [{"type": "text", "text": "The request is complete."}],
    }]);

    // Do
    let decoded = Checkpoint::load(&checkpoint.to_string()).unwrap();
    let restored = decoded.restore(config()).unwrap();
    let recaptured = Checkpoint::capture(&restored).unwrap();
    let recaptured = serde_json::to_value(recaptured).unwrap();

    // Assert
    assert_eq!(
        recaptured["turn"]["phase"]["pending"]["candidate"],
        checkpoint["turn"]["phase"]["pending"]["candidate"],
    );
}

#[test]
fn restore_defaults_optional_usage_counters_for_older_checkpoints() {
    let mut checkpoint = restorable_active_candidate_checkpoint();
    checkpoint["turn"]["phase"]["pending"]["candidate"]["usage"] = json!({
        "input_tokens": 10,
        "output_tokens": 2,
        "total_tokens": 12
    });

    let decoded = Checkpoint::load(&checkpoint.to_string()).unwrap();
    let restored = decoded.restore(config()).unwrap();
    let recaptured = serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap();

    assert_eq!(
        recaptured["turn"]["phase"]["pending"]["candidate"]["usage"],
        json!({
            "input_tokens": 10,
            "output_tokens": 2,
            "total_tokens": 12,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0
        })
    );
}

#[test]
fn checkpoint_round_trips_a_valid_invalid_json_completion_candidate() {
    let mut checkpoint = restorable_active_candidate_checkpoint();
    checkpoint["turn"]["phase"]["pending"]["candidate"]["message"]["content"] = json!([{
        "type": "tool_call",
        "id": "call-1",
        "name": "lookup",
        "arguments": {
            "type": "invalid_json",
            "raw": "{",
            "error": "EOF while parsing an object at line 1 column 1"
        }
    }]);
    checkpoint["turn"]["phase"]["pending"]["candidate"]["finish_reason"] = json!("tool_call");

    let decoded = Checkpoint::load(&checkpoint.to_string()).unwrap();
    let restored = decoded.restore(config()).unwrap();
    let recaptured = Checkpoint::capture(&restored).unwrap();

    assert_eq!(serde_json::to_value(recaptured).unwrap(), checkpoint);
}

#[test]
fn restore_rejects_invalid_pre_agent_content_and_pending_notifications() {
    let pre_agent = checkpoint_with_turn(json!({
        "type": "active",
        "turn_id": "turn-1",
        "iterations": 0,
        "phase": {
            "type": "awaiting_hook",
            "pending": {
                "hook": "pre_agent_turn",
                "hook_binding_ids": ["binding-1"],
                "user_content": [],
                "previous_turn": { "type": "idle" }
            }
        },
        "queued": { "type": "empty" },
        "pending_steer": [],
        "model_input_ready": false
    }));

    let mut notification = checkpoint_with_turn(json!({ "type": "idle" }));
    notification["notifications"] = json!([{
        "type": "pending",
        "notification": {
            "id": "notification-1",
            "source": {
                "type": "async_tool",
                "call_id": "",
                "status": "completed"
            },
            "level": "info",
            "message": ""
        }
    }]);

    for (label, checkpoint) in [
        ("empty pre-agent content", pre_agent),
        ("invalid pending notification", notification),
    ] {
        let checkpoint = Checkpoint::load(&checkpoint.to_string()).unwrap();
        assert!(checkpoint.restore(config()).is_err(), "restored {label}");
    }
}

#[test]
fn restore_reads_queued_agent_tasks_from_older_checkpoints_as_messages() {
    for saved_kind in [Some("task"), Some("message"), None] {
        // Prepare
        let mut source = json!({"type": "agent_message", "sender_agent_path": "/root/child"});
        if let Some(kind) = saved_kind {
            source["kind"] = json!(kind);
        }
        let mut checkpoint = checkpoint_with_turn(json!({ "type": "idle" }));
        checkpoint["notifications"] = json!([{
            "type": "pending",
            "notification": {
                "id": "notification-1",
                "source": source,
                "level": "info",
                "message": "Agent input",
                "content": [{"type": "text", "text": "retained advice"}]
            }
        }]);

        // Do
        let decoded = Checkpoint::load(&checkpoint.to_string()).unwrap();
        let restored = decoded.restore(config()).unwrap();
        let recaptured = serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap();

        // Assert
        assert_eq!(
            recaptured["pending_input"][0]["notification"]["source"],
            json!({"type": "agent_message", "sender_agent_path": "/root/child"}),
            "{saved_kind:?}"
        );
    }
}

fn saved_fixture(name: &str) -> Value {
    let path = format!(
        "{}/tests/fixtures/checkpoints/v1/{name}",
        env!("CARGO_MANIFEST_DIR")
    );
    let text = std::fs::read_to_string(&path).unwrap_or_else(|error| panic!("{path}: {error}"));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{path}: {error}"))
}

#[test]
fn decode_keeps_unknown_fields_on_turn_objects_and_writes_them_back() {
    let cases = vec![
        ("idle", saved_fixture("idle-empty.json"), "/turn"),
        (
            "terminal",
            saved_fixture("terminal-completed.json"),
            "/turn",
        ),
        (
            "failed outcome",
            saved_fixture("terminal-failed.json"),
            "/turn/outcome",
        ),
        (
            "failed error",
            saved_fixture("terminal-failed.json"),
            "/turn/outcome/error",
        ),
        (
            "compacting",
            saved_fixture("between-turn-manual-compaction.json"),
            "/turn",
        ),
        (
            "compaction projection",
            saved_fixture("between-turn-manual-compaction.json"),
            "/turn/projection",
        ),
        (
            "active turn",
            saved_fixture("active-hook-pre-llm.json"),
            "/turn",
        ),
        (
            "queued turn",
            saved_fixture("active-hook-pre-llm.json"),
            "/turn/queued",
        ),
        (
            "awaiting hook phase",
            saved_fixture("active-hook-pre-llm.json"),
            "/turn/phase",
        ),
        (
            "pending hook",
            saved_fixture("active-hook-pre-llm.json"),
            "/turn/phase/pending",
        ),
        (
            "awaiting completion phase",
            saved_fixture("active-awaiting-agent-completion.json"),
            "/turn/phase",
        ),
        (
            "awaiting compaction phase",
            saved_fixture("active-awaiting-compaction-completion.json"),
            "/turn/phase",
        ),
        (
            "cut-off retry",
            saved_fixture("active-awaiting-compaction-cut-off-retry.json"),
            "/turn/phase/projection/cut_off_retry",
        ),
        (
            "tool batch",
            restorable_active_tool_checkpoint(),
            "/turn/phase/batch",
        ),
        (
            "pre-agent hook",
            saved_fixture("active-hook-pre-agent.json"),
            "/turn/phase/pending",
        ),
    ];

    for (label, mut checkpoint, holder) in cases {
        checkpoint
            .pointer_mut(holder)
            .and_then(Value::as_object_mut)
            .unwrap_or_else(|| panic!("{label}: no object at {holder}"))
            .insert("future".to_owned(), json!(true));

        let loaded = Checkpoint::load(&checkpoint.to_string())
            .unwrap_or_else(|error| panic!("{label} rejected an unknown field: {error:?}"));
        let restored = loaded
            .restore(config())
            .unwrap_or_else(|error| panic!("{label} does not restore: {error:?}"));
        assert_eq!(
            serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
            checkpoint,
            "{label} does not write its unknown field back"
        );
    }
}

#[test]
fn decode_rejects_unknown_turn_discriminants() {
    let idle = checkpoint_with_turn(json!({ "type": "future_turn" }));

    let mut phase = saved_fixture("active-hook-pre-llm.json");
    phase["turn"]["phase"]["type"] = json!("future_phase");

    let mut hook = saved_fixture("active-hook-pre-llm.json");
    hook["turn"]["phase"]["pending"]["hook"] = json!("future_hook");

    let mut queued = saved_fixture("active-hook-pre-llm.json");
    queued["turn"]["queued"]["type"] = json!("future_queue");

    for (label, checkpoint) in [
        ("turn state", idle),
        ("active phase", phase),
        ("lifecycle hook", hook),
        ("queued turn", queued),
    ] {
        assert!(
            Checkpoint::load(&checkpoint.to_string()).is_err(),
            "{label} accepted a non-V1 representation"
        );
    }
}

#[test]
fn live_wire_types_reject_unknown_fields() {
    fn assert_rejects_unknown<T: serde::de::DeserializeOwned>(label: &str, mut payload: Value) {
        serde_json::from_value::<T>(payload.clone())
            .unwrap_or_else(|error| panic!("{label} valid payload failed to decode: {error}"));
        payload
            .as_object_mut()
            .expect("wire test payload must be an object")
            .insert("_future_unknown".to_string(), json!(1));
        let error = serde_json::from_value::<T>(payload)
            .err()
            .unwrap_or_else(|| panic!("{label} accepted an unknown field on the live wire"));
        assert!(
            error.to_string().contains("unknown field"),
            "{label} failed for an unexpected reason: {error}"
        );
    }

    assert_rejects_unknown::<crate::core::wire::user_message::OutputType>(
        "OutputType",
        json!({ "name": "answer", "schema": { "type": "object" } }),
    );
    assert_rejects_unknown::<crate::core::wire::message::InstructionsNote>(
        "InstructionsNote",
        json!({ "kind": "upsert", "key": "notes" }),
    );
    assert_rejects_unknown::<crate::core::features::notifications::NotificationSource>(
        "NotificationSource",
        json!({ "type": "async_tool", "call_id": "call-1", "status": "completed" }),
    );
    assert_rejects_unknown::<crate::core::hooks::HookContextMessage>(
        "HookContextMessage",
        json!({ "content": [{ "type": "text", "text": "hello" }] }),
    );
    assert_rejects_unknown::<crate::core::wire::message::StoredMessage>(
        "StoredMessage",
        json!({
            "message": { "role": "user", "content": [{ "type": "text", "text": "hello" }] },
            "source": "history"
        }),
    );
}

#[test]
fn checkpoint_v1_has_no_serde_deny_unknown_fields() {
    assert!(
        !strip_rust_comments_and_strings(concat!(
            "// #[serde(deny_unknown_fields)]\n",
            "/* outer /* inner */ #[serde(deny_unknown_fields)] */\n",
            "const S: &str = \"#[serde(deny_unknown_fields)]\";\n",
            r#"const C: char = '"'; // deny_unknown_fields"#,
            "\n",
            r##"const R0: &str = r"deny_unknown_fields \";"##,
            "\n",
            r##"const R1: &str = r#"inner "deny_unknown_fields" \"#;"##,
            "\n",
            r##"const BR: &[u8] = br#"inner "deny_unknown_fields" \"#;"##,
            "\n",
            r##"const CR: &std::ffi::CStr = cr#"inner "deny_unknown_fields" \"#;"##,
            "\n",
        ))
        .contains("deny_unknown_fields")
    );
    assert!(
        strip_rust_comments_and_strings("#[serde(tag = \"type\",\n    deny_unknown_fields)]")
            .contains("deny_unknown_fields")
    );
    assert!(
        strip_rust_comments_and_strings(concat!(
            r##"const R0: &str = r"trailing \";"##,
            "\n",
            r##"const R1: &str = r#"inner "deny_unknown_fields" \"#;"##,
            "\n",
            r##"const BR: &[u8] = br#"inner "deny_unknown_fields" \"#;"##,
            "\n",
            r##"const CR: &std::ffi::CStr = cr#"inner "deny_unknown_fields" \"#;"##,
            "\n",
            "str\"escaped \\\" quote\"\n",
            "#[serde(deny_unknown_fields)]\n",
        ))
        .contains("#[serde(deny_unknown_fields)]")
    );

    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("src/core/checkpoint/v1");
    let mut files = Vec::new();
    collect_rust_files(&root, &mut files);
    assert!(
        !files.is_empty(),
        "no Rust files found under {}",
        root.display()
    );

    let offenders: Vec<String> = files
        .into_iter()
        .filter(|path| {
            let source = std::fs::read_to_string(path)
                .unwrap_or_else(|error| panic!("failed to read {}: {error}", path.display()));
            strip_rust_comments_and_strings(&source).contains("deny_unknown_fields")
        })
        .map(|path| path.display().to_string())
        .collect();
    assert!(
        offenders.is_empty(),
        "checkpoint/v1 files must preserve unknown fields (ADR 0044 rule 7) and never use deny_unknown_fields: {offenders:?}"
    );
}

fn collect_rust_files(dir: &std::path::Path, out: &mut Vec<std::path::PathBuf>) {
    for entry in std::fs::read_dir(dir)
        .unwrap_or_else(|error| panic!("failed to read {}: {error}", dir.display()))
    {
        let path = entry.unwrap().path();
        if path.is_dir() {
            collect_rust_files(&path, out);
        } else if path.extension().and_then(|ext| ext.to_str()) == Some("rs") {
            out.push(path);
        }
    }
}

fn strip_rust_comments_and_strings(source: &str) -> String {
    let bytes = source.as_bytes();
    let mut out = String::with_capacity(source.len());
    let mut i = 0;
    let mut block_depth = 0usize;

    while i < bytes.len() {
        if block_depth > 0 {
            if bytes[i..].starts_with(b"/*") {
                block_depth += 1;
                i += 2;
            } else if bytes[i..].starts_with(b"*/") {
                block_depth -= 1;
                i += 2;
                out.push(' ');
            } else {
                i += 1;
            }
        } else if bytes[i..].starts_with(b"//") {
            while i < bytes.len() && bytes[i] != b'\n' {
                i += 1;
            }
        } else if bytes[i..].starts_with(b"/*") {
            block_depth = 1;
            i += 2;
        } else if bytes[i..].starts_with(b"'\"'") {
            i += 3;
        } else if bytes[i..].starts_with(b"'\\\"'") {
            i += 4;
        } else if let Some((content_start, hashes)) = raw_string_prefix(source, i) {
            i = content_start;
            while i < bytes.len() {
                if bytes[i] == b'"'
                    && i + 1 + hashes <= bytes.len()
                    && bytes[i + 1..i + 1 + hashes].iter().all(|&b| b == b'#')
                {
                    i += 1 + hashes;
                    break;
                }
                i += 1;
            }
            out.push(' ');
        } else if bytes[i] == b'"' {
            i += 1;
            while i < bytes.len() {
                let b = bytes[i];
                i += if b == b'\\' { 2 } else { 1 };
                if b == b'"' {
                    break;
                }
            }
            out.push(' ');
        } else {
            let ch = source[i..].chars().next().unwrap();
            out.push(ch);
            i += ch.len_utf8();
        }
    }

    out
}

fn raw_string_prefix(source: &str, i: usize) -> Option<(usize, usize)> {
    if source[..i]
        .chars()
        .next_back()
        .is_some_and(|ch| ch == '_' || ch.is_alphanumeric())
    {
        return None;
    }
    let bytes = source.as_bytes();
    let prefix_len = if bytes[i..].starts_with(b"br") || bytes[i..].starts_with(b"cr") {
        2
    } else if bytes[i] == b'r' {
        1
    } else {
        return None;
    };
    let mut j = i + prefix_len;
    while j < bytes.len() && bytes[j] == b'#' {
        j += 1;
    }
    if j < bytes.len() && bytes[j] == b'"' {
        Some((j + 1, j - (i + prefix_len)))
    } else {
        None
    }
}
