//! Client-only transcript rows go back under the row they were created below across snapshot rebuilds.

use serde_json::{json, Value};
use vibe_rs::server::PublicSessionState;
use vibe_rs::transcript::Transcript;

use crate::common::entries::msg;
use crate::support::session_state;

fn entry(id: &str, local: bool) -> Value {
    let role = if local { "command_status" } else { "assistant" };
    msg(id, role, id).completed().set("local", local).json()
}

fn state(history: Vec<Value>) -> PublicSessionState {
    session_state("session-1", history)
}

fn transcript() -> Transcript {
    let mut transcript = Transcript::default();
    for item in [
        entry("local-prefix", true),
        entry("server-first", false),
        entry("local-middle", true),
        entry("server-second", false),
        entry("local-suffix", true),
    ] {
        transcript.add(&json!({"entry": item}));
    }
    transcript
}

fn assert_order(transcript: &Transcript) {
    let ids = transcript.lines().map(|entry| entry.id).collect::<Vec<_>>();
    assert_eq!(
        ids,
        [
            "local-prefix",
            "server-first",
            "local-middle",
            "server-second",
            "local-suffix",
        ]
    );
}

#[test]
fn full_snapshot_appends_local_entries_after_foreign_history() {
    let mut transcript = transcript();
    transcript.load_snapshot(&state(vec![
        entry("foreign-first", false),
        entry("foreign-second", false),
    ]));
    let ids = transcript.lines().map(|entry| entry.id).collect::<Vec<_>>();
    assert_eq!(
        ids,
        [
            "foreign-first",
            "foreign-second",
            "local-prefix",
            "local-middle",
            "local-suffix",
        ]
    );
}

#[test]
fn live_snapshot_preserves_local_entry_positions() {
    let mut transcript = transcript();
    transcript.load_live_snapshot(&state(vec![
        entry("server-first", false),
        entry("server-second", false),
    ]));
    assert_order(&transcript);
}

fn ids(transcript: &Transcript) -> Vec<&str> {
    transcript.lines().map(|entry| entry.id).collect()
}

fn add(transcript: &mut Transcript, entries: impl IntoIterator<Item = Value>) {
    for item in entries {
        transcript.add(&json!({"entry": item}));
    }
}

fn interrupt(id: &str) -> Value {
    json!({"id": id, "type": "interrupt", "generationStatus": "completed", "local": true})
}

#[test]
fn a_full_read_of_the_same_session_keeps_local_entries_in_place() {
    let mut transcript = transcript();
    transcript.load_snapshot(&state(vec![
        entry("server-first", false),
        entry("server-second", false),
    ]));
    assert_order(&transcript);
}

#[test]
fn the_interrupt_marker_stays_above_the_next_prompt_when_the_cut_off_row_is_dropped() {
    let mut transcript = Transcript::default();
    let cut_off = msg("cut-off", "assistant", "Let me").set("generationStatus", "in_progress");
    add(&mut transcript, [entry("first", false), cut_off.json()]);
    add(
        &mut transcript,
        [
            interrupt("marker"),
            entry("next", false),
            entry("tool", false),
        ],
    );

    let kept = || {
        vec![
            entry("first", false),
            entry("next", false),
            entry("tool", false),
        ]
    };
    transcript.load_live_snapshot(&state(kept()));
    assert_eq!(ids(&transcript), ["first", "marker", "next", "tool"]);

    let mut with_cut_off = kept();
    with_cut_off.insert(1, entry("cut-off", false));
    transcript.load_live_snapshot(&state(with_cut_off));
    assert_eq!(
        ids(&transcript),
        ["first", "cut-off", "marker", "next", "tool"]
    );
}

#[test]
fn rows_whose_anchor_a_rewind_removed_go_to_the_end_of_the_session() {
    let mut transcript = Transcript::default();
    add(
        &mut transcript,
        [
            entry("kept", false),
            entry("kept-status", true),
            entry("rewound", false),
            entry("rewound-status", true),
            entry("rewound-reply", false),
        ],
    );

    transcript.load_live_snapshot(&state(vec![entry("kept", false), entry("new", false)]));

    assert_eq!(
        ids(&transcript),
        ["kept", "kept-status", "new", "rewound-status"]
    );
}

fn rows(transcript: &Transcript) -> Vec<&str> {
    (0..)
        .map_while(|index| transcript.entry(index))
        .map(|entry| entry.id)
        .collect()
}

/// A pre-agent hook line the server placed above the local echo of its prompt stays there across a snapshot.
#[test]
fn a_hook_line_above_its_prompt_echo_stays_above_it_after_a_snapshot() {
    let hook = json!({
        "id": "h", "type": "notice", "turnId": "t2", "level": "info", "message": "guard",
        "detail": {"kind": "hook_completed", "scope": "pre_agent", "hookName": "guard", "content": "Checked"},
    });
    let prompt = msg("p", "user", "hello")
        .completed()
        .set("local", true)
        .json();
    let mut transcript = Transcript::default();
    add(&mut transcript, [entry("a", false), prompt, hook.clone()]);
    assert_eq!(rows(&transcript), ["a", "h", "p"]);

    transcript.load_live_snapshot(&state(vec![entry("a", false), hook]));

    assert_eq!(rows(&transcript), ["a", "h", "p"]);
}

#[test]
fn a_prompt_promoted_below_turn_rows_stays_below_them_until_echoed() {
    let mut transcript = Transcript::default();
    let queued = msg("queued", "user", "next")
        .set("local", true)
        .set("pending", true);
    add(&mut transcript, [entry("turn-start", false), queued.json()]);
    add(&mut transcript, [entry("turn-end", false)]);
    transcript.patch_local("queued", |raw| raw["pending"] = json!(false));

    transcript.load_live_snapshot(&state(vec![
        entry("turn-start", false),
        entry("turn-end", false),
    ]));

    assert_eq!(ids(&transcript), ["turn-start", "turn-end", "queued"]);
}
