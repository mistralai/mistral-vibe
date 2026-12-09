//! Rewind lists a goal's "Goal set" line once the server marked a continuation that starts it.

use serde_json::{json, Value};

use crate::support::live;

fn user_message(id: &str, turn: &str, text: &str) -> Value {
    json!({
        "id": id,
        "type": "message",
        "role": "user",
        "turnId": turn,
        "content": [{"type": "text", "text": text}],
    })
}

fn goal_notice(id: &str, event: &str, goal: &str, starts_goal: Option<bool>) -> Value {
    let mut detail = json!({"kind": "goal", "event": event, "goalId": goal, "status": "active"});
    if event == "set" {
        detail["objective"] = json!("Ship it");
    }
    if let Some(flag) = starts_goal {
        detail["startsGoal"] = json!(flag);
    }
    json!({"id": id, "type": "notice", "level": "info", "message": event, "detail": detail})
}

fn targets(entries: &[Value]) -> Vec<(String, String)> {
    live(entries)
        .rewind_targets()
        .into_iter()
        .map(|(_, id, text)| (id, text.text))
        .collect()
}

#[test]
fn a_goal_the_server_marked_as_started_is_listed_as_its_set_command() {
    let listed = targets(&[
        user_message("u0", "t0", "hello"),
        goal_notice("set-1", "set", "g1", None),
        goal_notice("cont-1", "continued", "g1", Some(true)),
        user_message("u1", "t2", "later"),
    ]);

    assert_eq!(
        listed,
        [
            ("u0".to_owned(), "hello".to_owned()),
            ("set-1".to_owned(), "/goal Ship it".to_owned()),
            ("u1".to_owned(), "later".to_owned()),
        ]
    );
}

#[test]
fn a_goal_without_a_marked_start_is_not_listed() {
    let never_ran = targets(&[goal_notice("set-1", "set", "g1", None)]);
    let unmarked = targets(&[
        goal_notice("set-2", "set", "g2", None),
        goal_notice("cont-2", "continued", "g2", None),
    ]);
    let other_goal = targets(&[
        goal_notice("set-3", "set", "g3", None),
        goal_notice("cont-4", "continued", "g4", Some(true)),
    ]);

    assert!(never_ran.is_empty());
    assert!(unmarked.is_empty());
    assert!(other_goal.is_empty());
}
