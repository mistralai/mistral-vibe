//! Which hook notices mount, and where a tool's pre-tool hook lines sit.

use serde_json::json;
use vibe_rs::transcript::Transcript;

use crate::common::entries::{assistant, user};
use crate::support::session_state;

fn add_tool(transcript: &mut Transcript, id: &str, call: &str) {
    transcript.add(
        &json!({"entry": {"id": id, "type": "effect", "toolCallId": call,
                                     "detail": {"kind": "shell"}}}),
    );
}

fn add_pre_tool_hook(transcript: &mut Transcript, id: &str, call: &str) {
    for kind in ["hook_run_started", "hook_completed"] {
        transcript.add(
            &json!({"entry": {"id": format!("{id}-{kind}"), "type": "notice",
                                         "message": "hook",
                                         "detail": {"kind": kind, "scope": "pre_tool",
                                                    "toolCallId": call, "content": "checked",
                                                    "hookName": "guard"}}}),
        );
    }
}

fn order(transcript: &Transcript) -> Vec<String> {
    (0..transcript.entry_count())
        .map(|index| transcript.entry(index).unwrap().id.to_owned())
        .collect()
}

#[test]
fn hook_notices_mount_only_inside_an_open_container() {
    let mut transcript = Transcript::default();
    transcript.add(
        &json!({"entry": {"id": "n1", "type": "notice", "message": "hook",
                          "detail": {"kind": "hook_run_started", "scope": "pre_tool",
                                     "toolCallId": "t1"}}}),
    );
    transcript.add(
        &json!({"entry": {"id": "n2", "type": "notice", "message": "hook",
                          "detail": {"kind": "hook_completed", "scope": "pre_tool",
                                     "toolCallId": "t1", "content": "ran lint",
                                     "hookName": "lint"}}}),
    );
    // The lifecycle line is hidden; only the completed line with content mounts.
    assert_eq!(transcript.lines().count(), 1);

    let mut orphan = Transcript::default();
    orphan.add(
        &json!({"entry": {"id": "n2", "type": "notice", "message": "hook",
                          "detail": {"kind": "hook_completed", "scope": "pre_tool",
                                     "toolCallId": "t1", "content": "ran lint",
                                     "hookName": "lint"}}}),
    );
    // A completed hook outside any opened container renders nothing.
    assert_eq!(orphan.lines().count(), 0);
}

#[test]
fn parallel_tools_sit_below_their_own_pre_tool_hook_lines() {
    // Core runs every pre-tool hook of a batch before any of its tools starts.
    let mut transcript = Transcript::default();
    add_pre_tool_hook(&mut transcript, "h1", "c1");
    add_pre_tool_hook(&mut transcript, "h2", "c2");
    add_tool(&mut transcript, "e1", "c1");
    add_tool(&mut transcript, "e2", "c2");
    assert_eq!(
        order(&transcript),
        [
            "h1-hook_run_started",
            "h1-hook_completed",
            "e1",
            "h2-hook_run_started",
            "h2-hook_completed",
            "e2"
        ]
    );
}

#[test]
fn a_pre_tool_hook_line_after_its_tool_slots_in_above_it() {
    let mut transcript = Transcript::default();
    add_tool(&mut transcript, "e1", "c1");
    add_tool(&mut transcript, "e2", "c2");
    add_pre_tool_hook(&mut transcript, "h1", "c1");
    assert_eq!(
        order(&transcript),
        ["h1-hook_run_started", "h1-hook_completed", "e1", "e2"]
    );
}

#[test]
fn a_reused_call_id_pairs_each_tool_with_its_own_hook_lines() {
    let mut transcript = Transcript::default();
    add_pre_tool_hook(&mut transcript, "h1", "c1");
    add_tool(&mut transcript, "e1", "c1");
    transcript.add(&assistant("m1", "again").wrapped());
    add_pre_tool_hook(&mut transcript, "h2", "c1");
    add_tool(&mut transcript, "e2", "c1");
    assert_eq!(
        order(&transcript),
        [
            "h1-hook_run_started",
            "h1-hook_completed",
            "e1",
            "m1",
            "h2-hook_run_started",
            "h2-hook_completed",
            "e2"
        ]
    );
}

#[test]
fn a_tool_never_pairs_with_a_hook_line_past_a_message() {
    let mut transcript = Transcript::default();
    add_pre_tool_hook(&mut transcript, "h1", "c1");
    transcript.add(&assistant("m1", "next").wrapped());
    add_tool(&mut transcript, "e1", "c1");
    assert_eq!(
        order(&transcript),
        ["h1-hook_run_started", "h1-hook_completed", "m1", "e1"]
    );
}

#[test]
fn a_pre_agent_hook_line_mounts_in_its_own_turn_container() {
    let mut transcript = Transcript::default();
    transcript.add(
        &json!({"entry": {"id": "n1", "type": "notice", "message": "hook",
                          "detail": {"kind": "hook_run_started", "scope": "pre_agent"}}}),
    );
    transcript.add(
        &json!({"entry": {"id": "n2", "type": "notice", "message": "hook",
                          "detail": {"kind": "hook_completed", "scope": "pre_agent",
                                     "content": "Rewrote the message",
                                     "hookName": "redact"}}}),
    );
    assert_eq!(transcript.lines().count(), 1);

    let mut other_scope = Transcript::default();
    other_scope.add(
        &json!({"entry": {"id": "n1", "type": "notice", "message": "hook",
                          "detail": {"kind": "hook_run_started", "scope": "post_agent"}}}),
    );
    other_scope.add(
        &json!({"entry": {"id": "n2", "type": "notice", "message": "hook",
                          "detail": {"kind": "hook_completed", "scope": "pre_agent",
                                     "content": "Rewrote the message",
                                     "hookName": "redact"}}}),
    );
    // A post_agent run does not open the pre_agent container.
    assert_eq!(other_scope.lines().count(), 0);
}

#[test]
fn a_model_call_hook_line_mounts_in_its_own_container() {
    for scope in ["pre_llm", "post_llm"] {
        let mut transcript = Transcript::default();
        transcript.add(
            &json!({"entry": {"id": "n1", "type": "notice", "message": "hook",
                              "detail": {"kind": "hook_run_started", "scope": scope}}}),
        );
        transcript.add(
            &json!({"entry": {"id": "n2", "type": "notice", "message": "hook",
                              "detail": {"kind": "hook_completed", "scope": scope,
                                         "content": "Asked the model to try again",
                                         "hookName": "audit"}}}),
        );
        assert_eq!(transcript.lines().count(), 1, "{scope}");
    }
}

fn add_hook_notice(transcript: &mut Transcript, id: &str, kind: &str, call: &str) {
    transcript.add(
        &json!({"entry": {"id": id, "type": "notice", "message": "hook",
                          "detail": {"kind": kind, "scope": "pre_tool", "toolCallId": call,
                                     "content": "checked", "hookName": "guard"}}}),
    );
}

#[test]
fn a_hook_line_mounts_only_while_its_latest_run_is_open() {
    let mut transcript = Transcript::default();
    add_hook_notice(&mut transcript, "s1", "hook_run_started", "c1");
    add_hook_notice(&mut transcript, "s2", "hook_run_started", "c2");
    add_hook_notice(&mut transcript, "d2", "hook_run_completed", "c2");
    add_hook_notice(&mut transcript, "k1", "hook_completed", "c1");
    add_hook_notice(&mut transcript, "d1", "hook_run_completed", "c1");
    add_hook_notice(&mut transcript, "k2", "hook_completed", "c1");
    add_hook_notice(&mut transcript, "s3", "hook_run_started", "c1");
    add_hook_notice(&mut transcript, "k3", "hook_completed", "c1");
    let shown: Vec<_> = transcript.lines().map(|line| line.id.to_owned()).collect();
    // Another call's closed run leaves c1 open; c1's own completion closes it until it reopens.
    assert_eq!(shown, ["k1", "k3"]);
}

fn add_pre_agent_run(transcript: &mut Transcript, id: &str, names: &[&str]) {
    add_run(transcript, id, None, names);
}

fn add_prompt(transcript: &mut Transcript, id: &str, local: bool) {
    transcript.add(
        &json!({"entry": {"id": id, "type": "message", "role": "user", "local": local,
                          "content": [{"type": "text", "text": "go"}]}}),
    );
}

fn hook_names(transcript: &Transcript, id: &str) -> Vec<String> {
    let entry = transcript.lines().find(|line| line.id == id).unwrap();
    let names = entry
        .hook_lines
        .iter()
        .filter_map(|detail| detail.hook_name.clone());
    names.collect()
}

#[test]
fn pre_agent_hook_lines_hang_under_the_prompt_recorded_after_them() {
    let mut transcript = Transcript::default();
    add_pre_agent_run(&mut transcript, "r1", &["context", "gate"]);
    add_prompt(&mut transcript, "p1", false);
    let shown: Vec<_> = transcript.lines().map(|line| line.id.to_owned()).collect();
    assert_eq!(shown, ["p1"]);
    assert_eq!(hook_names(&transcript, "p1"), ["context", "gate"]);
}

#[test]
fn pre_agent_hook_lines_slot_in_above_the_local_echo_of_their_prompt() {
    let mut transcript = Transcript::default();
    add_prompt(&mut transcript, "p0", false);
    add_prompt(&mut transcript, "p1", true);
    add_pre_agent_run(&mut transcript, "r1", &["gate"]);
    add_prompt(&mut transcript, "p1", false);
    assert!(hook_names(&transcript, "p0").is_empty());
    assert_eq!(hook_names(&transcript, "p1"), ["gate"]);
}

#[test]
fn a_pre_agent_hook_line_without_a_prompt_below_keeps_its_own_row() {
    let mut transcript = Transcript::default();
    add_pre_agent_run(&mut transcript, "r1", &["gate"]);
    let shown: Vec<_> = transcript.lines().map(|line| line.id.to_owned()).collect();
    assert_eq!(shown, ["r1-gate"]);
}

fn pre_agent_run_entries(id: &str, turn: Option<&str>, names: &[&str]) -> Vec<serde_json::Value> {
    let notice = |suffix: &str, detail: serde_json::Value| {
        let mut entry = json!({"id": format!("{id}-{suffix}"), "type": "notice",
                               "message": "hook", "detail": detail});
        if let Some(turn) = turn {
            entry["turnId"] = json!(turn);
        }
        entry
    };
    let mut entries = vec![notice(
        "start",
        json!({"kind": "hook_run_started", "scope": "pre_agent"}),
    )];
    for name in names {
        entries.push(notice(
            name,
            json!({"kind": "hook_completed", "scope": "pre_agent",
                   "hookName": name, "content": "checked"}),
        ));
    }
    entries.push(notice(
        "end",
        json!({"kind": "hook_run_completed", "scope": "pre_agent"}),
    ));
    entries
}

fn add_run(transcript: &mut Transcript, id: &str, turn: Option<&str>, names: &[&str]) {
    for entry in pre_agent_run_entries(id, turn, names) {
        transcript.add(&json!({"entry": entry}));
    }
}

fn add_turn_run(transcript: &mut Transcript, id: &str, turn: &str, names: &[&str]) {
    add_run(transcript, id, Some(turn), names);
}

fn add_turn_prompt(transcript: &mut Transcript, id: &str, turn: &str) {
    transcript.add(
        &json!({"entry": {"id": id, "type": "message", "role": "user", "turnId": turn,
                          "content": [{"type": "text", "text": "go"}]}}),
    );
}

fn shown(transcript: &Transcript) -> Vec<String> {
    transcript.lines().map(|line| line.id.to_owned()).collect()
}

#[test]
fn a_hook_line_naming_its_turn_hangs_under_that_turns_prompt() {
    let mut transcript = Transcript::default();
    add_turn_run(&mut transcript, "r1", "t1", &["gate"]);
    add_turn_prompt(&mut transcript, "p1", "t1");
    assert_eq!(shown(&transcript), ["p1"]);
    assert_eq!(hook_names(&transcript, "p1"), ["gate"]);
}

#[test]
fn a_hook_line_of_a_turn_showing_no_prompt_keeps_its_row_above_the_next_prompt() {
    // A hidden turn its pre_agent hook blocked records the run and no prompt.
    let mut transcript = Transcript::default();
    add_turn_run(&mut transcript, "r1", "hidden", &["gate"]);
    add_turn_run(&mut transcript, "r2", "t2", &["context"]);
    add_turn_prompt(&mut transcript, "p2", "t2");
    assert_eq!(shown(&transcript), ["r1-gate", "p2"]);
    assert_eq!(hook_names(&transcript, "p2"), ["context"]);
}

#[test]
fn hook_lines_naming_their_turn_hang_under_its_local_echo_until_the_server_records_it() {
    let mut transcript = Transcript::default();
    add_turn_prompt(&mut transcript, "p0", "t0");
    add_prompt(&mut transcript, "p1", true);
    add_turn_run(&mut transcript, "r1", "t1", &["gate"]);
    assert_eq!(hook_names(&transcript, "p1"), ["gate"]);
    add_turn_prompt(&mut transcript, "p1", "t1");
    assert!(hook_names(&transcript, "p0").is_empty());
    assert_eq!(hook_names(&transcript, "p1"), ["gate"]);
}

#[test]
fn a_hook_line_naming_no_turn_is_replaced_by_a_later_run() {
    // An older session's rewind kept the hook run of the turn it cut, without its prompt.
    let mut transcript = Transcript::default();
    add_pre_agent_run(&mut transcript, "r1", &["gate"]);
    add_pre_agent_run(&mut transcript, "r2", &["gate"]);
    add_prompt(&mut transcript, "p1", false);
    assert_eq!(shown(&transcript), ["p1"]);
    assert_eq!(hook_names(&transcript, "p1"), ["gate"]);
}

#[test]
fn a_pending_prompt_takes_no_hook_lines() {
    let mut transcript = Transcript::default();
    add_turn_run(&mut transcript, "r1", "t1", &["gate"]);
    transcript.add(
        &json!({"entry": {"id": "q1", "type": "message", "role": "user", "pending": true,
                          "content": [{"type": "text", "text": "later"}]}}),
    );
    assert!(shown(&transcript).contains(&"r1-gate".to_owned()));
    assert!(hook_names(&transcript, "q1").is_empty());
}

#[test]
fn pre_agent_hook_lines_recorded_after_their_prompt_hang_under_it_live_and_on_snapshot() {
    let mut live = Transcript::default();
    add_prompt(&mut live, "p1", true);
    add_turn_prompt(&mut live, "p1", "t1");
    let before = live.entry_by_id("p1").unwrap().rev;

    add_turn_run(&mut live, "r1", "t1", &["context"]);
    let after_first = live.entry_by_id("p1").unwrap().rev;
    assert_ne!(after_first, before);
    assert_eq!(shown(&live), ["p1"]);
    assert_eq!(hook_names(&live, "p1"), ["context"]);

    add_turn_run(&mut live, "r2", "t1", &["gate", "audit"]);
    assert_ne!(live.entry_by_id("p1").unwrap().rev, after_first);
    // A subsequent local echo must not steal the settled turn's trailing hook lines.
    add_prompt(&mut live, "p2", true);
    assert_eq!(shown(&live), ["p1", "p2"]);
    assert_eq!(hook_names(&live, "p1"), ["context", "gate", "audit"]);
    assert!(hook_names(&live, "p2").is_empty());

    let mut history = vec![user("p1", "go").turn("t1").json()];
    history.extend(pre_agent_run_entries("r1", Some("t1"), &["context"]));
    history.extend(pre_agent_run_entries("r2", Some("t1"), &["gate", "audit"]));
    history.push(assistant("a1", "done").json());
    let mut resumed = Transcript::default();
    resumed.load_snapshot(&session_state("s", history));
    assert_eq!(shown(&resumed), ["p1", "a1"]);
    assert_eq!(hook_names(&resumed, "p1"), ["context", "gate", "audit"]);
}

#[test]
fn a_pre_agent_hook_line_after_a_prompt_with_another_or_missing_turn_keeps_its_row() {
    // A blocked or hidden next turn records its hook run without a prompt; it must not attach backward.
    let mut different_turn = Transcript::default();
    add_turn_prompt(&mut different_turn, "p1", "t1");
    add_turn_run(&mut different_turn, "r2", "hidden", &["gate"]);
    add_turn_prompt(&mut different_turn, "p2", "t2");
    assert_eq!(shown(&different_turn), ["p1", "r2-gate", "p2"]);
    assert!(hook_names(&different_turn, "p1").is_empty());
    assert!(hook_names(&different_turn, "p2").is_empty());

    // An older session without turnId never attaches a trailing hook run backward.
    let mut no_turn = Transcript::default();
    add_prompt(&mut no_turn, "p0", false);
    add_pre_agent_run(&mut no_turn, "r1", &["gate"]);
    assert_eq!(shown(&no_turn), ["p0", "r1-gate"]);
    assert!(hook_names(&no_turn, "p0").is_empty());
}

#[test]
fn a_same_turn_steer_never_takes_pre_agent_hook_lines() {
    let steer = user("s1", "also this")
        .turn("t1")
        .set("source", "turn_steer")
        .wrapped();
    let mut with_prompt = Transcript::default();
    add_turn_prompt(&mut with_prompt, "p1", "t1");
    add_turn_run(&mut with_prompt, "r1", "t1", &["gate"]);
    with_prompt.add(&steer);
    assert_eq!(shown(&with_prompt), ["p1", "s1"]);
    assert_eq!(hook_names(&with_prompt, "p1"), ["gate"]);
    assert!(hook_names(&with_prompt, "s1").is_empty());

    // Even without an opening prompt, a steer does not claim its turn's hook line.
    let mut steer_only = Transcript::default();
    add_turn_run(&mut steer_only, "r1", "t1", &["gate"]);
    steer_only.add(&steer);
    assert_eq!(shown(&steer_only), ["r1-gate", "s1"]);
    assert!(hook_names(&steer_only, "s1").is_empty());
}

#[test]
fn prompt_cache_rev_updates_when_pre_agent_hooks_move() {
    // Merged-queue head echo: hooks initially under q2 move to q1 when q1 settles with turn t1.
    let mut transcript = Transcript::default();
    add_prompt(&mut transcript, "q1", true);
    add_prompt(&mut transcript, "q2", true);
    add_turn_run(&mut transcript, "r1", "t1", &["gate"]);
    assert!(hook_names(&transcript, "q1").is_empty());
    assert_eq!(hook_names(&transcript, "q2"), ["gate"]);
    let q1_before = transcript.entry_by_id("q1").unwrap().rev;
    let q2_before = transcript.entry_by_id("q2").unwrap().rev;

    add_turn_prompt(&mut transcript, "q1", "t1");
    assert_eq!(hook_names(&transcript, "q1"), ["gate"]);
    assert!(hook_names(&transcript, "q2").is_empty());
    let q1_after = transcript.entry_by_id("q1").unwrap().rev;
    assert_ne!(q1_after, q1_before);
    assert_ne!(transcript.entry_by_id("q2").unwrap().rev, q2_before);
    assert_eq!(transcript.entry_by_id("q1").unwrap().rev, q1_after);
}
