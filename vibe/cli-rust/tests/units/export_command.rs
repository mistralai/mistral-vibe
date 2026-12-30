//! `/export`: the whole conversation as Markdown, where the file goes, and never overwriting one.

use std::path::{Path, PathBuf};

use serde_json::json;
use vibe_rs::commands::export::{default_name, markdown, target, write_new};
use vibe_rs::transcript::Transcript;

use crate::common::entries::{assistant, effect, msg, reasoning, user};

const ID: &str = "0000-1111-2222-abcdef12";

#[test]
fn renders_turns_and_tool_calls() {
    let bash = effect("t1", "shell", "completed")
        .set(
            "detail",
            json!({"kind": "shell", "toolName": "bash", "input": {"command": "ls"}}),
        )
        .set(
            "state",
            json!({"status": "completed", "outputText": "a.md\nb.md"}),
        );
    let transcript = Transcript::from_history(vec![
        user("u1", "List the docs").completed().json(),
        reasoning("r1", "thinking hard").completed().json(),
        bash.completed().json(),
        assistant("a1", "Two pages.").completed().json(),
        msg("l1", "command_status", "local row").local().json(),
        user("u2", "Thanks").completed().json(),
    ]);
    let expected = "# Docs refresh\n\n## User\n\nList the docs\n\n## Assistant\n\n### Tool: bash\n\n```json\n{\n  \"command\": \"ls\"\n}\n```\n\n```\na.md\nb.md\n```\n\nTwo pages.\n\n## User\n\nThanks\n";
    assert_eq!(markdown(Some(" Docs\nrefresh "), &transcript), expected);
}

#[test]
fn untitled_session_and_backticks_in_output() {
    let tool = effect("t1", "shell", "completed")
        .set("detail", json!({"kind": "shell", "toolName": "bash"}))
        .set(
            "state",
            json!({"status": "completed", "outputText": "```rust\nfn x() {}\n```"}),
        );
    let text = markdown(
        None,
        &Transcript::from_history(vec![tool.completed().json()]),
    );
    assert!(text.starts_with("# Vibe session\n"), "{text}");
    assert!(
        text.contains("\n````\n```rust\nfn x() {}\n```\n````\n"),
        "{text}"
    );
}

#[test]
fn leaves_out_what_is_still_streaming() {
    let running = effect("t1", "shell", "running")
        .set("detail", json!({"kind": "shell", "toolName": "bash"}))
        .set(
            "state",
            json!({"status": "running", "outputText": "partial"}),
        );
    let streaming = assistant("a2", "Half a rep").status("in_progress");
    let transcript = Transcript::from_history(vec![
        user("u1", "Go").completed().json(),
        assistant("a1", "Done.").completed().json(),
        running.json(),
        streaming.json(),
    ]);
    let expected = "# Vibe session\n\n## User\n\nGo\n\n## Assistant\n\nDone.\n";
    assert_eq!(markdown(None, &transcript), expected);
}

#[test]
fn resolves_paths_against_the_session_folder() {
    let base = Path::new("/work/project");
    let home = Path::new("/home/me");
    let resolved = |args| target(args, base, home);
    assert_eq!(resolved(""), Some(base.to_path_buf()));
    assert_eq!(resolved("notes/chat.md"), Some(base.join("notes/chat.md")));
    assert_eq!(resolved("~/chat.md"), Some(home.join("chat.md")));
    assert_eq!(resolved("../chat.md"), Some(PathBuf::from("/work/chat.md")));
    assert_eq!(
        resolved("/tmp/chat.md"),
        Some(PathBuf::from("/tmp/chat.md"))
    );
    assert_eq!(resolved("-"), None);
}

#[test]
fn a_file_path_is_never_overwritten() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("chat.md");
    assert_eq!(write_new(path.clone(), ID, "# One\n").unwrap(), path);
    let error = write_new(path.clone(), ID, "# Two\n").unwrap_err();
    assert!(
        error.contains("already exists: pass another path to /export"),
        "{error}"
    );
    assert_eq!(std::fs::read_to_string(&path).unwrap(), "# One\n");
}

#[test]
fn a_folder_gets_the_next_free_default_name() {
    let dir = tempfile::tempdir().unwrap();
    let folder = dir.path().to_path_buf();
    let first = write_new(folder.clone(), ID, "# One\n").unwrap();
    let second = write_new(folder.clone(), ID, "# Two\n").unwrap();
    assert_eq!(first, folder.join("vibe-session-abcdef12.md"));
    assert_eq!(second, folder.join("vibe-session-abcdef12-2.md"));
    assert_eq!(default_name(ID, 3), "vibe-session-abcdef12-3.md");
    assert_eq!(std::fs::read_to_string(first).unwrap(), "# One\n");
}

#[test]
fn keeps_edits_subagent_answers_and_failures() {
    let edit = json!({
        "id": "edit", "type": "effect", "generationStatus": "completed",
        "detail": {"kind": "file_edit", "toolName": "edit", "input": {"filePath": "a.py", "oldString": "x = 1", "newString": "x = 2"}},
        "state": {"status": "completed", "output": {"file": "a.py", "previousContent": "whole old file",
            "occurrences": [{"startLine": 3, "oldText": "    x = 1", "newText": "    x = 2"}]}}
    });
    let spawn = json!({
        "id": "spawn", "type": "effect", "generationStatus": "completed",
        "detail": {"kind": "subagent", "toolName": "subagent.spawn", "input": {"agentName": "explore-1"}, "childSessionId": "child-session"},
        "state": {"status": "completed", "output": {"response": "found the grouping code"}}
    });
    let answer = json!({
        "id": "notification", "type": "message", "role": "user", "source": "harness",
        "content": [
            {"type": "text", "text": concat!(
                "Runtime notification:\n",
                r#"{"id":"subagent:child-session:explore-1:1:completed","source":{"type":"subagent","agent_name":"explore-1"}}"#
            )},
            {"type": "text", "text": "found the grouping code"}
        ]
    });
    let failed = json!({
        "id": "failed", "type": "agent_result", "generationStatus": "completed",
        "agentPath": "root/review-2", "outcome": "failed", "message": "rate limited\n# retry later"
    });
    let text = markdown(
        None,
        &Transcript::from_history(vec![edit, spawn, answer, failed]),
    );
    assert!(text.contains("\"newString\": \"x = 2\""), "{text}");
    assert!(text.contains("-    x = 1\n+    x = 2"), "{text}");
    assert!(!text.contains("whole old file"), "{text}");
    assert!(
        text.contains("\n```\nfound the grouping code\n```\n"),
        "{text}"
    );
    assert_eq!(text.matches("found the grouping code").count(), 1, "{text}");
    assert!(
        text.contains("\n> review-2 failed: rate limited\n> # retry later\n"),
        "{text}"
    );
}

#[test]
fn an_empty_subagent_answer_keeps_the_tool_result() {
    let spawn = json!({
        "id": "spawn", "type": "effect", "generationStatus": "completed",
        "detail": {"kind": "subagent", "toolName": "subagent.spawn", "input": {"agentName": "explore-1"}, "childSessionId": "child-session"},
        "state": {"status": "completed", "output": {"response": "spawn result"}}
    });
    let answer = json!({
        "id": "notification", "type": "message", "role": "user", "source": "harness",
        "content": [
            {"type": "text", "text": concat!(
                "Runtime notification:\n",
                r#"{"id":"subagent:child-session:explore-1:1:completed","source":{"type":"subagent","agent_name":"explore-1"}}"#
            )},
            {"type": "text", "text": ""}
        ]
    });
    let transcript = Transcript::from_history(vec![spawn, answer]);
    assert_eq!(transcript.entry(0).unwrap().attached_output, Some(""));
    let text = markdown(None, &transcript);
    assert!(text.contains("spawn result"), "{text}");
}

#[test]
fn keeps_summaries_goals_and_whole_errors() {
    let summary = json!({
        "id": "summary", "type": "checkpoint", "generationStatus": "completed", "kind": "summary",
        "message": "Conversation summarized", "details": {"summary": "We fixed the parser."}
    });
    let create_goal = effect("g1", "tool", "completed")
        .set("detail", json!({"kind": "tool", "toolName": "vibe.create_goal", "input": {"objective": "Ship it"}}))
        .set("state", json!({"status": "completed", "output": {"ok": true}}));
    let goal = json!({
        "id": "goal", "type": "notice", "level": "info", "message": "Goal set",
        "detail": {"kind": "goal", "event": "set", "goalId": "g", "objective": "Ship it"}
    });
    let long_error = format!("{}END", "E".repeat(6_000));
    let failed = effect("t1", "shell", "failed")
        .set("detail", json!({"kind": "shell", "toolName": "bash"}))
        .set(
            "state",
            json!({"status": "failed", "error": {"message": long_error}}),
        );
    let text = markdown(
        None,
        &Transcript::from_history(vec![
            summary,
            user("u1", "Now add docs").completed().json(),
            create_goal.completed().json(),
            goal,
            failed.completed().json(),
        ]),
    );
    assert!(
        text.starts_with(
            "# Vibe session\n\n> Conversation summarized\n>\n> We fixed the parser.\n\n## User\n"
        ),
        "{text}"
    );
    assert!(text.contains("\n> Goal set · Ship it\n"), "{text}");
    assert!(text.contains(&format!("Error: {long_error}\n")), "{text}");
}

#[test]
fn images_and_html_render_inert() {
    let reply = "See ![x](https://evil.example/?d=1) <img src=\"https://evil.example\">\n\n```\n![kept](code)\n```";
    let text = markdown(
        Some("![t](https://evil.example/t)"),
        &Transcript::from_history(vec![assistant("a1", reply).completed().json()]),
    );
    assert!(
        text.starts_with("# [t](https://evil.example/t)\n"),
        "{text}"
    );
    assert!(
        text.contains("See [x](https://evil.example/?d=1) &lt;img src=\"https://evil.example\">"),
        "{text}"
    );
    assert!(text.contains("```\n![kept](code)\n```"), "{text}");
}

#[test]
fn escaped_html_blocks_do_not_reactivate_images() {
    use pulldown_cmark::{Event, Parser, Tag};

    let reply = "<div>\n![diagram](https://example.org/diagram.png)\n</div>\n\n![chart][ref]";
    let transcript = Transcript::from_history(vec![
        assistant("a1", reply).completed().json(),
        user("u2", "[ref]: https://example.org/chart.png")
            .completed()
            .json(),
    ]);
    let text = markdown(None, &transcript);
    assert!(
        text.contains("&lt;div>\n[diagram](https://example.org/diagram.png)"),
        "{text}"
    );
    assert!(
        !Parser::new(&text).any(|event| matches!(
            event,
            Event::Start(Tag::Image { .. }) | Event::Html(_) | Event::InlineHtml(_)
        )),
        "{text}"
    );
}

#[test]
fn a_trailing_separator_asks_for_a_folder() {
    let dir = tempfile::tempdir().unwrap();
    let missing = target("out/", dir.path(), dir.path()).unwrap();
    let error = write_new(missing, ID, "# One\n").unwrap_err();
    assert!(
        error.contains("is not a folder: create it or pass another path to /export"),
        "{error}"
    );
    assert!(!dir.path().join("out").exists());
    std::fs::create_dir(dir.path().join("out")).unwrap();
    let folder = target("out/", dir.path(), dir.path()).unwrap();
    let written = write_new(folder, ID, "# One\n").unwrap();
    assert_eq!(
        written,
        dir.path().join("out").join("vibe-session-abcdef12.md")
    );
}

#[cfg(unix)]
#[test]
fn the_file_is_private_and_a_symlink_is_refused() {
    use std::os::unix::fs::PermissionsExt;
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("chat.md");
    write_new(path.clone(), ID, "# One\n").unwrap();
    let mode = std::fs::metadata(&path).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o600);
    let link = dir.path().join("link.md");
    let victim = dir.path().join("victim.md");
    std::os::unix::fs::symlink(&victim, &link).unwrap();
    let error = write_new(link, ID, "# Two\n").unwrap_err();
    assert!(error.contains("already exists"), "{error}");
    assert!(!victim.exists());
}
