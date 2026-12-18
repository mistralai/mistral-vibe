//! Effect wire types: header summary, body presence, and warning projection.

use serde_json::{json, Value};
use vibe_rs::server::EffectEntry;

fn effect(entry: Value) -> EffectEntry {
    serde_json::from_value(entry).unwrap()
}

fn body(effect: &EffectEntry) -> Vec<String> {
    effect.body().into_iter().map(|line| line.text).collect()
}

#[test]
fn summary_reads_settled_suffix_and_running_status_text() {
    let running = effect(json!({
        "detail": {"kind": "shell", "display": {"verb": "Running",
            "message": "tail app.log", "statusText": "Running command"}},
        "state": {"status": "running", "outputText": "42%"}
    }));
    assert_eq!(running.summary(), ("Running", "tail app.log", ""));
    assert_eq!(running.output_text(), "42%");
    assert_eq!(running.status_text(), "Running command");
    // A running call unfolds what it has streamed so far, and nothing before its first output.
    assert!(running.has_body());
    assert_eq!(body(&running), ["42%"]);
    let silent = effect(
        json!({"detail": {"kind": "shell"}, "state": {"status": "running", "outputText": " \n"}}),
    );
    assert!(!silent.has_body());
    let indented = effect(json!({"detail": {"kind": "shell"},
        "state": {"status": "running", "outputText": "\n    Compiling foo\nwarning\n"}}));
    assert_eq!(body(&indented), ["    Compiling foo", "warning"]);

    let settled = effect(json!({
        "detail": {"kind": "web_fetch", "display": {"verb": "Fetching", "message": "url"}},
        "state": {"status": "completed", "display": {"success": true,
            "verb": "Fetched", "message": "url", "suffix": "(truncated)"}}
    }));
    assert_eq!(settled.summary(), ("Fetched", "url", "(truncated)"));
}

#[test]
fn has_body_counts_output_fallback_text_and_warnings() {
    let base = json!({"detail": {"kind": "file_read", "display": {"verb": "Read"}}});
    let entry = |state: Value| effect(json!({"detail": base["detail"], "state": state}));

    let read = entry(json!({"status": "completed",
        "output": {"filePath": "app.py", "content": "x"}}));
    assert!(read.has_body());
    assert_eq!(read.code_path(), Some("app.py"));

    let warnings = entry(json!({"status": "completed",
        "output": {"filePath": "app.py", "content": "x"},
        "display": {"warnings": ["over quota"]}}));
    assert_eq!(warnings.result_warnings()[0], "over quota");

    // The result widget only exists when the output does, so a warnings-only
    // entry is expandable but renders no warning rows.
    let no_output = entry(json!({"status": "completed", "display": {
        "warnings": ["over quota"]}}));
    assert!(no_output.has_body());
    assert!(no_output.result_warnings().is_empty());

    // Grep's widget yields its warnings ahead of its null-result guard.
    let grep = effect(json!({
        "detail": {"kind": "file_search", "display": {"verb": "Searched"}},
        "state": {"status": "completed", "display": {"warnings": ["over quota"]}}
    }));
    assert_eq!(grep.result_warnings()[0], "over quota");

    let fallback = entry(json!({"status": "completed", "outputText": "deny reason"}));
    assert!(fallback.has_body());
    assert!(fallback.result_warnings().is_empty());

    let bare = entry(json!({"status": "completed", "display": {"success": true}}));
    assert!(!bare.has_body());
    assert!(!bare.is_muted() && bare.is_terminal());
}

#[test]
fn agent_tools_count_as_subagent_effects_under_both_namespaces() {
    // `subagent.` is the deprecated pre-rename prefix of `agents.`.
    for tool_name in ["agents.send_message", "subagent.send_message"] {
        let entry = effect(json!({"detail": {"kind": "tool", "toolName": tool_name}}));
        assert!(entry.is_subagent(), "{tool_name} is a subagent effect");
    }
    let other = effect(json!({"detail": {"kind": "tool", "toolName": "agentsx.read"}}));
    assert!(!other.is_subagent());
}

#[test]
fn subagent_body_keeps_status_paths_and_generic_output() {
    let spawn = json!({
        "kind": "subagent",
        "toolName": "subagent.spawn",
        "display": {"verb": "Explored"}
    });
    let wait = json!({
        "kind": "tool",
        "toolName": "subagent.wait",
        "display": {"verb": "Waited"}
    });
    let effect = |detail: Value, state: Value| effect(json!({"detail": detail, "state": state}));

    let failed = effect(
        spawn.clone(),
        json!({"status": "failed", "error": {"message": "boom"}}),
    );
    assert_eq!(body(&failed), ["Error: boom"]);

    let skipped = effect(
        spawn.clone(),
        json!({"status": "skipped", "reason": "hook deny"}),
    );
    assert_eq!(body(&skipped), ["Skipped: hook deny"]);

    let cancelled = effect(
        wait.clone(),
        json!({"status": "cancelled", "reason": "user"}),
    );
    assert_eq!(body(&cancelled), ["Skipped: user"]);

    let fallback = effect(
        spawn.clone(),
        json!({"status": "completed", "outputText": "deny reason"}),
    );
    assert_eq!(body(&fallback), ["deny reason"]);

    let success = effect(
        spawn,
        json!({"status": "completed", "output": {
            "response": "\x1b[31mdone\x1b[0m", "completed": true
        }}),
    );
    assert_eq!(body(&success), ["response: done", "completed: True"]);

    let wait_ok = effect(
        wait,
        json!({"status": "completed", "output": {"type": "success"}}),
    );
    assert_eq!(body(&wait_ok), ["type: success"]);
}

#[test]
fn a_huge_failed_tool_error_body_is_capped() {
    use vibe_rs::utils::text::{MESSAGE_MAX_CHARS, MESSAGE_TRUNCATION_MARKER};
    let failed = effect(json!({
        "detail": {"kind": "tool", "toolName": "file_system.read_file"},
        "state": {"status": "failed", "error": {"message": "A".repeat(1_200_000)}}
    }));
    assert_eq!(
        body(&failed),
        [format!(
            "Error: {}{MESSAGE_TRUNCATION_MARKER}",
            "A".repeat(MESSAGE_MAX_CHARS)
        )]
    );
}

fn answered(questions: &[(&str, &str, &str)]) -> EffectEntry {
    let asked: Vec<Value> = questions
        .iter()
        .map(|(header, question, answer)| {
            json!({"question": question, "header": header, "options": [{"label": answer}]})
        })
        .collect();
    let answers: Vec<Value> = questions
        .iter()
        .map(|(_, question, answer)| json!({"question": question, "answer": answer}))
        .collect();
    effect(json!({
        "detail": {"kind": "user_question", "input": {"questions": asked},
            "display": {"verb": "Asking", "message": "q"}},
        "state": {"status": "completed", "output": {"answers": answers, "cancelled": false},
            "display": {"success": true, "verb": "Answered", "message": "\"q\" → a"}}
    }))
}

#[test]
fn answered_questions_fold_to_a_count_with_one_aligned_row_each() {
    let many = answered(&[
        (
            "Answered row",
            "How should the row look?",
            "Header + answer",
        ),
        ("Scope", "How far should I go?", "Answered row only"),
    ]);
    assert_eq!(many.summary(), ("Answered", "2 questions", ""));
    assert_eq!(
        body(&many),
        [
            "Answered row → Header + answer",
            "Scope        → Answered row only"
        ]
    );
}

#[test]
fn a_single_answer_folds_to_its_header_and_opens_on_the_full_question() {
    let one = answered(&[("Focus", "Which part of the repo?", "vibe/core")]);
    assert_eq!(one.summary(), ("Answered", "Focus → vibe/core", ""));
    assert_eq!(body(&one), ["Which part of the repo?", "→ vibe/core"]);

    let headerless = answered(&[("", "Which part of the repo?", "vibe/core")]);
    assert_eq!(
        headerless.summary(),
        ("Answered", "Which part of the repo? → vibe/core", "")
    );
}

#[test]
fn a_dismissed_question_has_nothing_to_unfold() {
    let dismissed = effect(json!({
        "detail": {"kind": "user_question", "input": {"questions": []},
            "display": {"verb": "Asking", "message": "q"}},
        "state": {"status": "completed", "output": {"answers": [], "cancelled": true}}
    }));
    assert!(body(&dismissed).is_empty());
    assert!(!dismissed.has_body());
    assert!(answered(&[("Focus", "Which part?", "vibe/core")]).has_body());
}

#[test]
fn answered_rows_strip_control_characters_from_headers_and_questions() {
    let many = answered(&[("Two\nlines", "First?", "a"), ("Scope", "Second?", "b")]);
    assert_eq!(body(&many), ["Two lines → a", "Scope     → b"]);

    let one = answered(&[("Focus", "Which\rpart\u{7}?", "vibe/core")]);
    assert_eq!(body(&one), ["Which", "part?", "→ vibe/core"]);
}

#[test]
fn answers_to_the_same_question_keep_their_own_header() {
    let twice = answered(&[
        ("Backend", "Which one?", "a"),
        ("Frontend", "Which one?", "b"),
    ]);
    assert_eq!(body(&twice), ["Backend  → a", "Frontend → b"]);
}
