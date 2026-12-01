//! A settled tool group's header ends with how long its calls took.

use serde_json::{json, Value};
use vibe_rs::transcript::Transcript;

use crate::common::entries::{self, assistant};
use crate::support::live;

fn effect(id: &str, created: u64, updated: u64) -> Value {
    entries::effect(id, "shell", "completed")
        .set("createdAt", created)
        .set("updatedAt", updated)
        .json()
}

fn untimed(id: &str) -> Value {
    entries::effect(id, "shell", "completed").json()
}

fn reply(id: &str) -> Value {
    assistant(id, "Done.").json()
}

fn header(transcript: &Transcript) -> String {
    transcript.entry(0).unwrap().group.expect("groups").label()
}

#[test]
fn a_settled_group_spans_its_first_creation_to_its_last_update() {
    let settled = live(&[
        effect("e1", 10_000, 10_500),
        effect("e2", 11_000, 82_500),
        reply("m1"),
    ]);
    assert_eq!(header(&settled), "Ran 2 commands · 1m 12s");
    assert_eq!(settled.entry(1).unwrap().group.unwrap().elapsed_ms, None);
}

#[test]
fn a_running_group_shows_no_duration() {
    let mut call = effect("e2", 11_000, 22_000);
    call["state"]["status"] = json!("running");
    let running = live(&[effect("e1", 10_000, 10_500), call]);
    // The settled command folds the running one in: what matters is the missing ` · ` duration.
    assert_eq!(header(&running), "Ran 2 commands");
}

/// A running wait is hidden and leaves the group reading as done, but its end is not known yet.
#[test]
fn a_hidden_running_wait_holds_back_the_duration() {
    let mut wait = effect("e3", 12_000, 12_000);
    wait["detail"] = json!({"kind": "tool", "toolName": "self.wait"});
    wait["state"]["status"] = json!("running");
    let waiting = live(&[
        effect("e1", 10_000, 10_500),
        effect("e2", 11_000, 22_000),
        wait,
    ]);
    assert_eq!(header(&waiting), "Ran 2 commands");
}

#[test]
fn a_group_shows_a_duration_from_one_second() {
    let at = |end| {
        live(&[
            effect("e1", 10_000, 10_100),
            effect("e2", 10_200, end),
            reply("m1"),
        ])
    };
    assert_eq!(header(&at(10_999)), "Ran 2 commands");
    assert_eq!(header(&at(11_000)), "Ran 2 commands · 1s");
}

/// History rebuilt from stored messages stamps each entry once, so its span is not a duration.
#[test]
fn a_group_never_updated_after_creation_or_without_timestamps_shows_no_duration() {
    let rebuilt = live(&[
        effect("e1", 10_000, 10_000),
        effect("e2", 12_000, 12_000),
        reply("m1"),
    ]);
    assert_eq!(header(&rebuilt), "Ran 2 commands");
    assert_eq!(
        header(&live(&[untimed("e1"), untimed("e2"), reply("m1")])),
        "Ran 2 commands"
    );
}
