//! Live tool-group tail semantics (finalize lifecycle).

use std::collections::HashSet;

use serde_json::json;
use vibe_rs::server::PublicSessionState;
use vibe_rs::transcript::Transcript;

use crate::common::entries::user;
use crate::support::live;

fn effect(id: &str, state: &str) -> serde_json::Value {
    json!({
        "id": id,
        "type": "effect",
        "detail": {"kind": "shell", "display": {"verb": "Running"}},
        "state": {"status": state},
    })
}

/// A user's `!` command: the standalone `shell` tool, with what it printed.
fn manual_shell(id: &str) -> serde_json::Value {
    json!({
        "id": id,
        "type": "effect",
        "detail": {"toolName": "shell", "kind": "shell", "display": {"verb": "Running"}},
        "state": {"status": "completed", "output": {"stdout": "a.txt\n", "stderr": ""}},
    })
}

fn user_message(id: &str) -> serde_json::Value {
    user(id, "hi").json()
}

fn answered_callback(id: &str) -> serde_json::Value {
    json!({
        "id": id,
        "type": "callback",
        "callbackId": id,
        "title": "Tool approval",
        "detail": {"kind": "tool_approval", "request": {}},
        "state": {"status": "answered"},
        "generationStatus": "completed",
    })
}

fn server_notice(id: &str) -> serde_json::Value {
    json!({
        "id": id,
        "type": "notice",
        "level": "info",
        "message": "Session title updated",
        "detail": {"kind": "session_title_updated", "title": "t"},
    })
}

fn scheduled_loop_notice(id: &str) -> serde_json::Value {
    json!({
        "id": id,
        "type": "notice",
        "level": "info",
        "message": "Loop fired",
        "detail": {"kind": "scheduled_loop_fired", "loopId": "l1"},
    })
}

fn agent_change(id: &str) -> serde_json::Value {
    json!({
        "id": id,
        "type": "checkpoint",
        "kind": "agent_change",
        "details": {"agent": "ask"},
    })
}

fn unknown_entry(id: &str) -> serde_json::Value {
    json!({"id": id, "type": "future_kind"})
}

/// The same history mounted by a rebuild.
fn rebuilt(entries: &[serde_json::Value]) -> Transcript {
    let state = json!({
        "eventId": 0,
        "session": {"id": "s"},
        "history": entries,
    });
    let mut transcript = Transcript::default();
    transcript.load_snapshot(&serde_json::from_value::<PublicSessionState>(state).unwrap());
    transcript
}

/// Whether the first entry's group still spins.
fn running(transcript: &Transcript) -> bool {
    !transcript
        .entry(0)
        .unwrap()
        .group
        .expect("first entry groups")
        .finalized
}

#[test]
fn trailing_group_settles_on_a_failed_or_interrupted_turn() {
    // A turn error finalizes the open group.
    let mut tail = live(&[effect("e1", "completed"), effect("e2", "completed")]);
    tail.finalize_tool_group();
    assert!(!running(&tail));
}

#[test]
fn trailing_group_settles_on_a_later_non_groupable_entry() {
    // A new entry that cannot join the group finalizes it, and a groupable
    // entry afterwards opens the next one.
    let closed = live(&[
        effect("e1", "completed"),
        effect("e2", "completed"),
        user_message("m1"),
    ]);
    assert!(!running(&closed));
    let reopened = live(&[
        effect("e1", "completed"),
        effect("e2", "completed"),
        user_message("m1"),
        effect("e3", "completed"),
        effect("e4", "completed"),
    ]);
    assert!(!running(&reopened));
    assert!(!reopened.entry(3).unwrap().group.expect("groups").finalized);
}

#[test]
fn trailing_group_settles_on_a_rebuild() {
    // A persisted history ending on tool calls (CLI killed mid-turn) must
    // settle on resume, as a rebuild finalizes the trailing group.
    let history = [effect("e1", "completed"), effect("e2", "completed")];
    assert!(running(&live(&history)));
    assert!(!running(&rebuilt(&history)));
    assert_eq!(
        rebuilt(&history).expandable_ids(),
        vec!["tool-group:e1".to_owned()]
    );
}

/// A widget-less entry never opens a second block, and the header and border land on the calls that paint (VIBE-4587).
#[test]
fn widget_less_entries_keep_call_rounds_in_one_group() {
    for (case, entry, at, first, last) in [
        ("callback between", answered_callback("cb1"), 1, 0, 2),
        ("server notice between", server_notice("n1"), 1, 0, 2),
        ("unknown entry between", unknown_entry("u1"), 1, 0, 2),
        ("agent change between", agent_change("c1"), 1, 0, 2),
        // The notice paints nothing: the fired loop shows on its prompt instead.
        ("loop notice", scheduled_loop_notice("n1"), 1, 0, 2),
        ("callback first", answered_callback("cb1"), 0, 1, 2),
        ("callback last", answered_callback("cb1"), 2, 0, 1),
    ] {
        let mut entries = vec![effect("e1", "completed"), effect("e2", "completed")];
        entries.insert(at, entry);
        let transcript = live(&entries);
        let group = |index| transcript.entry(index).unwrap().group.unwrap();
        assert_eq!(transcript.expandable_ids(), ["tool-group:e1"], "{case}");
        assert!(group(first).first && group(last).last, "{case}");
    }
}

#[test]
fn a_loop_prompt_or_a_local_notice_splits_call_rounds() {
    let mut local_notice = server_notice("n1");
    local_notice["local"] = true.into();
    for (case, between) in [
        (
            "scheduled loop prompt",
            vec![user_message("u1"), scheduled_loop_notice("n1")],
        ),
        ("local notice", vec![local_notice]),
    ] {
        let mut entries = vec![effect("e1", "completed"), effect("e2", "completed")];
        entries.extend(between);
        entries.extend([effect("e3", "completed"), effect("e4", "completed")]);
        let ids = live(&entries).expandable_ids();
        assert_eq!(ids, ["tool-group:e1", "tool-group:e3"], "{case}");
    }
}

/// A `!` command shows what it printed without a click, like a question, and Ctrl+O never folds it (VIBE-6599).
#[test]
fn a_manual_shell_command_opens_unfolded() {
    let transcript = live(&[
        manual_shell("s1"),
        user_message("m1"),
        effect("e1", "completed"),
    ]);
    let mut expanded = HashSet::new();
    assert!(transcript.entry(0).unwrap().is_open(&expanded));
    assert!(!transcript.entry(2).unwrap().is_open(&expanded));
    assert!(!transcript.expandable_ids().contains(&"s1".to_owned()));
    // A click folds it, and a second one opens it again.
    assert_eq!(transcript.toggle_fold(&mut expanded, "s1"), Some(false));
    assert!(!transcript.entry(0).unwrap().is_open(&expanded));
    assert_eq!(transcript.toggle_fold(&mut expanded, "s1"), Some(true));
    assert!(transcript.entry(0).unwrap().is_open(&expanded));
}
