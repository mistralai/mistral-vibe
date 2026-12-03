//! Which runs fold into a tool group, and how its header counts calls and distinct files.

use serde_json::{json, Value};
use vibe_rs::transcript::Transcript;

use crate::common::entries::{self, assistant, user};
use crate::support::live;

fn effect(id: &str, state: &str) -> Value {
    effect_of_kind(id, state, Some("shell"))
}

fn effect_of_kind(id: &str, state: &str, kind: Option<&str>) -> Value {
    json!({"id": id, "type": "effect", "detail": {"kind": kind}, "state": {"status": state}})
}

fn reasoning(id: &str) -> Value {
    entries::reasoning(id, "thinking").json()
}

#[test]
fn a_single_call_stays_ungrouped() {
    let transcript = live(&[
        effect("e1", "completed"),
        user("m1", "hi").json(),
        effect("e2", "completed"),
        effect("e3", "completed"),
    ]);
    assert!(transcript.entry(0).unwrap().group.is_none());
    assert_eq!(
        transcript.expandable_ids(),
        vec!["tool-group:e2".to_owned()]
    );
}

#[test]
fn a_second_call_groups_the_first() {
    let mut transcript = live(&[effect("e1", "running")]);
    assert!(transcript.entry(0).unwrap().group.is_none());
    transcript.add(&json!({"entry": effect("e2", "running")}));
    let group = transcript.entry(0).unwrap().group.expect("groups");
    assert!(group.first);
    assert_eq!(group.running, vec![("shell", 2)]);
}

/// Only painted rows count: a hidden thinking node leaves its call alone.
#[test]
fn a_call_groups_with_reasoning_only_while_reasoning_shows() {
    let mut transcript = live(&[reasoning("r1"), effect("e1", "completed")]);
    assert!(transcript.entry(1).unwrap().group.is_none());
    transcript.set_show_reasoning(true);
    let group = transcript.entry(1).unwrap().group.expect("groups");
    assert!(group.reasoning);
    let header = transcript.entry(0).unwrap().group.expect("groups");
    assert_eq!(header.kinds, vec![("shell", 1)]);
}

/// Hiding thinking drops a reasoning-only run entirely but keeps the calls of a mixed one.
#[test]
fn hiding_reasoning_removes_reasoning_only_runs_and_keeps_calls() {
    let mut transcript = live(&[
        reasoning("r1"),
        reasoning("r2"),
        assistant("m1", "separator").json(),
        reasoning("r3"),
        effect("e1", "completed"),
    ]);
    let ids = |transcript: &Transcript| -> Vec<String> {
        transcript.lines().map(|line| line.id.to_owned()).collect()
    };
    transcript.set_show_reasoning(true);
    assert_eq!(ids(&transcript), ["r1", "r2", "m1", "r3", "e1"]);
    let reasoning_only = transcript.group_of("r1").expect("groups");
    assert!(reasoning_only.reasoning && reasoning_only.kinds.is_empty());
    assert!(transcript.group_of("e1").expect("groups").reasoning);

    transcript.set_show_reasoning(false);
    assert_eq!(ids(&transcript), ["m1", "e1"]);
    assert!(transcript.group_of("r1").is_none());
    assert!(transcript.group_of("e1").is_none());
}

#[test]
fn unknown_and_missing_kinds_count_as_one_tool_label() {
    let transcript = live(&[
        effect_of_kind("e1", "completed", Some("cron")),
        effect_of_kind("e2", "completed", Some("scratchpad")),
        effect_of_kind("e3", "completed", None),
    ]);
    let group = transcript.group_of("e1").expect("groups");
    assert_eq!(group.kinds, vec![("tool", 3)]);
    assert_eq!(group.label(), "Called 3 tools");
}

#[test]
fn interleaved_unknown_kinds_share_the_first_tool_label() {
    let transcript = live(&[
        effect_of_kind("e1", "completed", Some("tool")),
        effect_of_kind("e2", "completed", Some("file_read")),
        effect_of_kind("e3", "completed", Some("tool")),
        effect_of_kind("e4", "completed", Some("shell")),
        effect_of_kind("e5", "completed", Some("todo")),
    ]);
    let group = transcript.group_of("e1").expect("groups");
    assert_eq!(
        group.label(),
        "Called 2 tools, read 1 file, ran 1 command, updated todos 1 time"
    );
}

#[test]
fn kinds_sharing_a_verb_merge_into_one_segment() {
    let calls = |state: &str| {
        live(&[
            effect_of_kind("e1", state, Some("shell")),
            effect_of_kind("e2", state, Some("file_read")),
            effect_of_kind("e3", state, Some("file_search")),
            effect_of_kind("e4", state, Some("shell")),
            effect_of_kind("e5", state, Some("web_search")),
        ])
    };
    let settled = calls("completed");
    assert_eq!(
        settled.group_of("e1").expect("groups").label(),
        "Ran 2 commands, 1 search and 1 web search, read 1 file"
    );
    let running = calls("running");
    assert_eq!(
        running.group_of("e1").expect("groups").label(),
        "Running 2 commands, 1 search and 1 web search, reading 1 file"
    );
}

/// A live group counts each call as running until it settles, next to the settled calls of its kind.
#[test]
fn a_live_group_counts_running_calls_apart_from_settled_ones() {
    let mut transcript = live(&[effect_of_kind("e1", "running", Some("tool"))]);
    transcript.add(&json!({"entry": effect_of_kind("e2", "running", Some("tool"))}));
    let label = |transcript: &Transcript| transcript.group_of("e1").expect("groups").label();
    assert_eq!(label(&transcript), "Calling 2 tools");

    transcript.add(&json!({"entry": effect_of_kind("e1", "completed", Some("tool"))}));
    assert_eq!(label(&transcript), "Calling 1 tool, called 1 tool");

    transcript.add(&json!({"entry": effect_of_kind("e3", "running", Some("tool"))}));
    transcript.add(&json!({"entry": effect_of_kind("e4", "running", Some("shell"))}));
    assert_eq!(
        label(&transcript),
        "Calling 2 tools, running 1 command, called 1 tool"
    );

    transcript.add(&json!({"entry": effect_of_kind("e2", "completed", Some("tool"))}));
    transcript.add(&json!({"entry": effect_of_kind("e3", "completed", Some("tool"))}));
    assert_eq!(label(&transcript), "Running 1 command, called 3 tools");
}

/// A running command after settled ones reads `Running 1 command, ran 2 commands`.
#[test]
fn a_running_command_reads_apart_from_settled_commands() {
    let transcript = live(&[
        effect_of_kind("e1", "completed", Some("shell")),
        effect_of_kind("e2", "completed", Some("shell")),
        effect_of_kind("e3", "running", Some("shell")),
    ]);
    let label = transcript.group_of("e1").expect("groups").label();
    assert_eq!(label, "Running 1 command, ran 2 commands");
}

/// A running call keeps its verb next to a settled kind sharing the past verb.
#[test]
fn a_running_search_reads_apart_from_a_settled_command() {
    let transcript = live(&[
        effect_of_kind("e1", "completed", Some("shell")),
        effect_of_kind("e2", "running", Some("file_search")),
    ]);
    let label = transcript.group_of("e1").expect("groups").label();
    assert_eq!(label, "Running 1 search, ran 1 command");
}

/// A running subagent keeps its wording next to settled commands: it can run for minutes.
#[test]
fn a_running_subagent_does_not_fold_into_settled_commands() {
    let transcript = live(&[
        effect_of_kind("e1", "completed", Some("shell")),
        effect_of_kind("e2", "running", Some("subagent")),
    ]);
    let label = transcript.group_of("e1").expect("groups").label();
    assert_eq!(label, "Running 1 subagent, ran 1 command");
}

/// A finalized group reads as settled even when a call never reported its verdict.
#[test]
fn a_finalized_group_reads_as_settled() {
    let mut transcript = live(&[
        effect_of_kind("e1", "running", Some("tool")),
        effect_of_kind("e2", "completed", Some("tool")),
    ]);
    transcript.finalize_tool_group();
    assert_eq!(
        transcript.group_of("e1").expect("groups").label(),
        "Called 2 tools"
    );
}

/// A steer below a group leaves it live while its call runs and the turn does, then settled.
#[test]
fn a_steer_keeps_a_running_call_live_until_it_settles() {
    let mut transcript = split_while_running(user("s1", "also check the docs").json());
    assert!(!finalized(&transcript));

    transcript.add(&json!({"entry": in_turn(effect("e2", "completed"), "t1")}));
    assert!(finalized(&transcript));
}

/// A turn that ends, or is interrupted, with the call still running settles the split group.
#[test]
fn a_split_group_settles_when_its_turn_stops_running() {
    let mut transcript = split_while_running(user("s1", "also check the docs").json());
    transcript.set_active_turn(None);
    assert!(finalized(&transcript));
}

/// A reply splits a group like a steer does: its running call still keeps it live.
#[test]
fn a_reply_keeps_a_running_call_live_too() {
    let transcript = split_while_running(assistant("m1", "still building").json());
    assert!(!finalized(&transcript));
}

/// A call left running by an earlier turn never keeps its group live.
#[test]
fn a_call_of_another_turn_does_not_keep_a_split_group_live() {
    let mut transcript = split_while_running(user("s1", "next").json());
    transcript.set_active_turn(Some("t2".to_owned()));
    assert!(finalized(&transcript));
}

fn in_turn(mut entry: Value, turn: &str) -> Value {
    entry["turnId"] = json!(turn);
    entry
}

/// Turn `t1` runs `e1` (settled) and `e2` (running), then `row` splits them off the tail.
fn split_while_running(row: Value) -> Transcript {
    let mut transcript = live(&[
        in_turn(effect("e1", "completed"), "t1"),
        in_turn(effect("e2", "running"), "t1"),
    ]);
    transcript.set_active_turn(Some("t1".to_owned()));
    transcript.add(&json!({"entry": in_turn(row, "t1")}));
    transcript
}

fn finalized(transcript: &Transcript) -> bool {
    transcript.group_of("e1").expect("groups").finalized
}

fn tool_call(id: &str, state: &str, tool_name: &str) -> Value {
    json!({"id": id, "type": "effect",
           "detail": {"kind": "tool", "toolName": tool_name},
           "state": {"status": state}})
}

/// A running wait is hidden: the waiting status line says it. A sleep runs
/// inside its program, so it stays a visible call.
#[test]
fn a_running_wait_is_hidden_until_it_settles_and_a_sleep_stays_visible() {
    let mut transcript = live(&[
        effect_of_kind("e1", "completed", Some("subagent")),
        effect_of_kind("e2", "completed", Some("subagent")),
        tool_call("e3", "running", "self.wait"),
    ]);
    let ids = |transcript: &Transcript| -> Vec<String> {
        transcript.lines().map(|line| line.id.to_owned()).collect()
    };
    assert_eq!(ids(&transcript), ["e1", "e2"]);
    assert_eq!(
        transcript.group_of("e1").expect("groups").label(),
        "Ran 2 subagents"
    );

    transcript.add(&json!({"entry": tool_call("e3", "completed", "self.wait")}));
    assert_eq!(ids(&transcript), ["e1", "e2", "e3"]);
    assert_eq!(
        transcript.group_of("e1").expect("groups").label(),
        "Ran 2 subagents, waited for background work"
    );

    let transcript = live(&[
        effect_of_kind("e1", "running", Some("tool")),
        tool_call("e2", "running", "self.sleep"),
    ]);
    assert_eq!(ids(&transcript), ["e1", "e2"]);
    assert_eq!(
        transcript.group_of("e1").expect("groups").label(),
        "Calling 2 tools"
    );
}

/// A settled wait reads as what the agent did; a sleep counts as an ordinary call.
#[test]
fn a_settled_wait_reads_as_waiting_and_a_sleep_as_a_call() {
    let transcript = live(&[
        tool_call("e1", "completed", "self.wait"),
        tool_call("e2", "completed", "self.sleep"),
        effect_of_kind("e3", "completed", Some("tool")),
    ]);
    assert_eq!(
        transcript.group_of("e1").expect("groups").label(),
        "Waited for background work, called 2 tools"
    );
}

fn file_call(id: &str, kind: &str, path: Option<&str>) -> Value {
    let mut call = effect_of_kind(id, "completed", Some(kind));
    call["detail"]["input"] = json!(path.map(|path| json!({"filePath": path})));
    call
}

#[test]
fn file_kinds_count_distinct_paths() {
    let transcript = live(&[
        file_call("e1", "file_edit", Some("a.py")),
        file_call("e2", "file_read", Some("a.py")),
        file_call("e3", "file_edit", Some("a.py")),
        file_call("e4", "file_read", Some("b.py")),
        file_call("e5", "file_edit", Some("a.py")),
        file_call("e6", "file_read", Some("a.py")),
        file_call("e7", "file_write", Some("c.py")),
        file_call("e8", "file_write", Some("c.py")),
        effect("e9", "completed"),
        effect("e10", "completed"),
    ]);
    let group = transcript.group_of("e1").expect("groups");
    assert_eq!(
        group.kinds,
        vec![
            ("file_edit", 1),
            ("file_read", 2),
            ("file_write", 1),
            ("shell", 2)
        ]
    );
    assert_eq!(
        group.label(),
        "Edited 1 file, read 2 files, wrote 1 file, ran 2 commands"
    );
}

#[test]
fn file_calls_without_a_path_count_each_call() {
    let transcript = live(&[
        file_call("e1", "file_read", None),
        file_call("e2", "file_read", None),
        file_call("e3", "file_read", Some("a.py")),
        file_call("e4", "file_read", Some("a.py")),
    ]);
    let group = transcript.group_of("e1").expect("groups");
    assert_eq!(group.label(), "Read 3 files");
}

#[test]
fn assistant_text_still_splits_call_rounds() {
    let transcript = live(&[
        effect("e1", "completed"),
        effect("e2", "completed"),
        assistant("m1", "Working on it.").json(),
        effect("e3", "completed"),
        effect("e4", "completed"),
    ]);
    assert_eq!(
        transcript.expandable_ids(),
        vec!["tool-group:e1".to_owned(), "tool-group:e3".to_owned()]
    );
}
