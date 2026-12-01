//! Subagent completion notifications attach to the matching effect.

use serde_json::{json, Value};
use vibe_rs::transcript::Transcript;

fn add(transcript: &mut Transcript, entry: Value) {
    transcript.add(&json!({"entry": entry}));
}

#[test]
fn child_session_match_outranks_later_agent_name_match() {
    let mut transcript = Transcript::default();
    add(
        &mut transcript,
        json!({
            "id": "spawn",
            "type": "effect",
            "detail": {
                "kind": "subagent",
                "toolName": "subagent.spawn",
                "input": {"agentName": "explore-1"},
                "childSessionId": "child-session",
                "display": {"verb": "Exploring"}
            },
            "state": {"status": "completed"}
        }),
    );
    add(
        &mut transcript,
        json!({
            "id": "wait",
            "type": "effect",
            "detail": {
                "kind": "tool",
                "toolName": "subagent.wait",
                "input": {"agentName": "explore-1"},
                "display": {"verb": "Waiting"}
            },
            "state": {"status": "running"}
        }),
    );
    // Harness 0.4.5 `_notifications.notification_id` embeds the child session ID.
    add(
        &mut transcript,
        json!({
            "id": "notification",
            "type": "message",
            "role": "user",
            "source": "harness",
            "content": [
                {"type": "text", "text": concat!(
                    "Runtime notification:\n",
                    r#"{"id":"subagent:child-session:explore-1:1:completed","source":{"type":"subagent","agent_name":"explore-1"}}"#
                )},
                {"type": "text", "text": "spawn result"}
            ]
        }),
    );

    assert_eq!(
        transcript.entry(0).unwrap().attached_output,
        Some("spawn result")
    );
    assert_eq!(transcript.entry(1).unwrap().attached_output, None);
}

#[test]
fn agent_name_remains_the_fallback_without_a_linked_spawn() {
    let mut transcript = Transcript::default();
    add(
        &mut transcript,
        json!({
            "id": "wait",
            "type": "effect",
            "detail": {
                "kind": "tool",
                "toolName": "subagent.wait",
                "input": {"agentName": "explore-1"},
                "display": {"verb": "Waiting"}
            },
            "state": {"status": "running"}
        }),
    );
    add(
        &mut transcript,
        json!({
            "id": "notification",
            "type": "message",
            "role": "user",
            "source": "harness",
            "content": [
                {"type": "text", "text": concat!(
                    "Runtime notification:\n",
                    r#"{"id":"subagent:child-session:explore-1:1:completed","source":{"type":"subagent","agent_name":"explore-1"}}"#
                )},
                {"type": "text", "text": "wait result"}
            ]
        }),
    );

    assert_eq!(
        transcript.entry(0).unwrap().attached_output,
        Some("wait result")
    );
}

fn spawn_effect(child_session_id: &str) -> Value {
    json!({
        "id": "spawn",
        "type": "effect",
        "detail": {
            "kind": "subagent",
            "toolName": "agents.spawn",
            "input": {"task": "review", "agent": "generic"},
            "agentName": "qa-tester",
            "childSessionId": child_session_id,
            "display": {"verb": "Starting"}
        },
        "state": {"status": "completed"}
    })
}

fn agent_result(outcome: &str, message: Option<&str>, output: Option<&str>) -> Value {
    json!({
        "id": "result",
        "type": "agent_result",
        "agentPath": "/root/qa-tester",
        "childSessionId": "child-session",
        "outcome": outcome,
        "message": message,
        "output": output
    })
}

fn shown_ids(transcript: &Transcript) -> Vec<String> {
    transcript
        .lines_from(0)
        .map(|entry| entry.id.to_owned())
        .collect()
}

#[test]
fn a_completed_agent_result_attaches_its_answer_to_the_spawn() {
    let mut transcript = Transcript::default();
    add(&mut transcript, spawn_effect("child-session"));
    add(
        &mut transcript,
        agent_result("completed", None, Some("All good.")),
    );

    assert_eq!(
        transcript.entry(0).unwrap().attached_output,
        Some("All good.")
    );
    assert_eq!(shown_ids(&transcript), ["spawn"]);
}

#[test]
fn a_failed_agent_result_stays_a_row_of_its_own() {
    let mut transcript = Transcript::default();
    add(&mut transcript, spawn_effect("child-session"));
    add(
        &mut transcript,
        agent_result("failed", Some("Timed out (ReadTimeout)."), None),
    );

    assert_eq!(transcript.entry(0).unwrap().attached_output, None);
    assert_eq!(shown_ids(&transcript), ["spawn", "result"]);
}

fn send_message_effect() -> Value {
    json!({
        "id": "send",
        "type": "effect",
        "detail": {
            "kind": "tool",
            "toolName": "agents.send_message",
            "input": {"agent_path": "/root/qa-tester", "message": "again"},
            "display": {"verb": "Running"}
        },
        "state": {"status": "completed"}
    })
}

#[test]
fn a_send_message_by_agent_path_takes_the_completed_answer() {
    let mut transcript = Transcript::default();
    add(&mut transcript, send_message_effect());
    let mut result = agent_result("completed", None, Some("Second answer."));
    result["childSessionId"] = Value::Null;
    add(&mut transcript, result);

    assert_eq!(
        transcript.entry(0).unwrap().attached_output,
        Some("Second answer.")
    );
}

#[test]
fn the_answer_after_a_failure_attaches_to_the_send_message_that_resumed_the_subagent() {
    let mut transcript = Transcript::default();
    add(&mut transcript, spawn_effect("child-session"));
    add(
        &mut transcript,
        agent_result("failed", Some("Timed out (ReadTimeout)."), None),
    );
    add(&mut transcript, send_message_effect());
    let mut result = agent_result("completed", None, Some("Second answer."));
    result["id"] = json!("result-2");
    add(&mut transcript, result);

    assert_eq!(transcript.entry(0).unwrap().attached_output, None);
    assert_eq!(
        transcript.entry(2).unwrap().attached_output,
        Some("Second answer.")
    );
    assert_eq!(shown_ids(&transcript), ["spawn", "result", "send"]);
}

#[test]
fn an_unknown_outcome_does_not_read_as_the_answer() {
    let mut transcript = Transcript::default();
    add(&mut transcript, spawn_effect("child-session"));
    add(
        &mut transcript,
        agent_result("expired", None, Some("Partial answer.")),
    );

    assert_eq!(transcript.entry(0).unwrap().attached_output, None);
}
