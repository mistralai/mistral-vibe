//! Exported history keeps speaker boundaries and tool results.

use serde_json::json;
use vibe_rs::commands::export::markdown;
use vibe_rs::transcript::Transcript;

use crate::common::entries::{assistant, effect, user};

#[test]
fn a_retry_does_not_include_the_discarded_partial_answer() {
    // app_server.models.DiscardedGenerationOutcome also covers interrupted replies.
    let cut =
        assistant("a1", "Hi the").set("outcome", json!({"type":"discarded", "cause":"interrupt"}));
    let history = Transcript::from_history(vec![
        cut.completed().json(),
        assistant("a2", "Hi there.").completed().json(),
    ]);
    assert_eq!(
        markdown(None, &history),
        "# Vibe session\n\n## Assistant\n\nHi there.\n"
    );
}

#[test]
fn an_unclosed_fence_does_not_swallow_the_next_speaker() {
    for fence in ["```", "~~~~"] {
        let prompt = format!("{fence}rust\nlet x = 1;");
        let history = Transcript::from_history(vec![
            user("u", &prompt).completed().json(),
            assistant("a", "OK").completed().json(),
        ]);
        let text = markdown(None, &history);
        assert!(
            text.contains(&format!("{prompt}\n{fence}\n\n## Assistant\n\nOK")),
            "{text}"
        );
    }
}

#[test]
fn manual_shell_commands_belong_to_the_user() {
    let shell = effect("sh", "shell", "completed").set(
        "detail",
        json!({"kind":"shell", "toolName":"shell", "input":{"command":"pwd"}}),
    );
    let text = markdown(
        None,
        &Transcript::from_history(vec![shell.completed().json()]),
    );
    assert!(text.contains("## User\n\n### Tool: shell"), "{text}");
}

#[test]
fn legacy_edit_results_use_the_reported_strings() {
    let edit = effect("e", "file_edit", "completed").set("state", json!({
        "status": "completed", "output": {"file": "a.py", "oldString": "before", "newString": "after"}
    }));
    let text = markdown(
        None,
        &Transcript::from_history(vec![edit.completed().json()]),
    );
    assert!(text.contains("-before\n+after"), "{text}");
}

#[test]
fn search_sources_keep_their_addresses() {
    let search = effect("s", "web_search", "completed").set("state", json!({
        "status":"completed", "output":{"sources":[{"title":"Guide", "url":"https://example.org/guide"}]}
    }));
    let text = markdown(
        None,
        &Transcript::from_history(vec![search.completed().json()]),
    );
    assert!(text.contains("Guide (https://example.org/guide)"), "{text}");
}
