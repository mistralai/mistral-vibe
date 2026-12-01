//! What `c` copies, end to end: an answer's Markdown blocks in their source shape, and a tool output's indent; `markdown_plain` covers each Markdown shape.

use serde_json::json;
use vibe_rs::session_nav;

use crate::session_nav_support::{conversation, navigate};
use crate::support::message;

fn copied(markdown: &str) -> String {
    let mut app = conversation(
        vec![
            message("u1", "user", "go"),
            message("a1", "assistant", markdown),
        ],
        true,
    );
    navigate(&mut app);
    let item = session_nav::current(&app).cloned().expect("the answer");
    let (transcript, _) = vibe_rs::subagents::active_transcript(&app);
    session_nav::text::shown(transcript, &item).unwrap_or_default()
}

#[test]
fn c_copies_each_block_in_its_source_shape() {
    let markdown = "# Title\n\nSome **bold** and `code`.\n\n```rust\nfn main() {\n    println!(\"│ not a table │\");\n}\n```\n\n- one\n- two\n\n1. first\n2. second\n\n> quoted\n\n---\n\n| a | bb |\n|---|---|\n| 1 | 22 |\n| 3 | 44 |";
    assert_eq!(
        copied(markdown),
        "Title\n\nSome bold and code.\n\nfn main() {\n    println!(\"│ not a table │\");\n}\n\n- one\n- two\n\n1. first\n2. second\n\n> quoted\n\n---\n\n| a | bb |\n|---|---|\n| 1 | 22 |\n| 3 | 44 |"
    );
}

#[test]
fn c_keeps_a_tool_output_s_first_line_indent() {
    let call = json!({
        "id": "t1", "type": "effect", "generationStatus": "completed",
        "detail": {"kind": "shell", "toolName": "bash", "input": {"command": "cat a.py"}},
        "state": {"status": "completed", "output": {"stdout": "    indented\nflush", "returncode": 0}},
    });
    let mut app = conversation(vec![message("u1", "user", "show"), call], false);
    navigate(&mut app);
    let item = session_nav::current(&app).cloned().expect("the call");
    let (transcript, _) = vibe_rs::subagents::active_transcript(&app);
    let text = session_nav::text::shown(transcript, &item).unwrap_or_default();
    assert!(text.starts_with("    indented"), "{text:?}");
}
