//! Denied tool effects render `Denied` while preserving targets, reasons, and other failures.

use serde_json::{json, Value};
use vibe_rs::server::EffectEntry;

fn effect(entry: Value) -> EffectEntry {
    serde_json::from_value(entry).unwrap()
}

fn body(effect: &EffectEntry) -> Vec<String> {
    effect.body().into_iter().map(|line| line.text).collect()
}

fn failed_tool(
    kind: &str,
    settled_verb: &str,
    target: &str,
    code: Option<&str>,
    msg: &str,
) -> EffectEntry {
    effect(json!({
        "detail": {
            "kind": kind,
            "display": {
                "verb": "Running",
                "message": target,
                "settledVerb": settled_verb,
                "settledMessage": target
            }
        },
        "state": {
            "status": "failed",
            "error": {"code": code, "message": msg},
            "display": {"success": false, "verb": "", "message": msg}
        }
    }))
}

#[test]
fn uses_denied_verb_while_keeping_target_and_error_body_when_tool_is_denied() {
    let reason = "Tool execution denied by approval callback";
    for (kind, settled_verb, target) in [
        ("file_write", "Created", "denied_write.txt"),
        ("file_edit", "Edited", "existing.txt"),
        ("shell", "Ran", "echo bash-denied > denied_bash.txt"),
    ] {
        let entry = failed_tool(kind, settled_verb, target, Some("tool_denied"), reason);
        assert_eq!(entry.summary(), ("Denied", target, ""), "{kind}");
        assert_eq!(body(&entry), [format!("Error: {reason}")], "{kind}");
    }
}

#[test]
fn preserves_settled_verb_when_tool_fails_without_tool_denied_code() {
    for (kind, settled_verb, target, code, msg) in [
        (
            "shell",
            "Ran",
            "false",
            None,
            "Command exited with status 1",
        ),
        (
            "file_edit",
            "Edited",
            "app.rs",
            Some("tool_error"),
            "No match found",
        ),
        (
            "file_write",
            "Created",
            "/etc/hosts",
            Some("permission_denied"),
            "Permission denied",
        ),
    ] {
        let entry = failed_tool(kind, settled_verb, target, code, msg);
        assert_eq!(entry.summary(), (settled_verb, target, ""), "{kind}");
        assert_eq!(body(&entry), [format!("Error: {msg}")], "{kind}");
    }
}

#[test]
fn preserves_completed_verb_even_when_error_field_carries_tool_denied() {
    let completed = effect(json!({
        "detail": {
            "kind": "file_write",
            "display": {"verb": "Creating", "message": "ok.txt", "settledVerb": "Created", "settledMessage": "ok.txt"}
        },
        "state": {
            "status": "completed",
            "error": {"code": "tool_denied", "message": "ignored"},
            "display": {"success": true, "verb": "Created", "message": "ok.txt"}
        }
    }));
    assert_eq!(completed.summary(), ("Created", "ok.txt", ""));
}
