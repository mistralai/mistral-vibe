//! Unit tests covering private worker scheduling and out-of-order event delivery.

use std::sync::Arc;

use serde_json::json;

use crate::app::App;
use crate::transcript_search::{self, worker::Event, Source};

#[test]
fn stale_query_event_after_current_generation_does_not_redispatch() {
    let mut app = App::default();
    app.view.transcript.add(&json!({
        "entry": {
            "type": "message",
            "id": "u1",
            "role": "user",
            "content": [{ "type": "text", "text": "alpha beta" }],
            "generationStatus": "completed"
        }
    }));
    app.view.transcript.add(&json!({
        "entry": {
            "type": "message",
            "id": "w1",
            "role": "command_warning",
            "content": [{ "type": "text", "text": "alpha warning" }],
            "generationStatus": "completed"
        }
    }));

    // Local command_warning role is tagged as Notice, not Assistant.
    transcript_search::command(&mut app, "alpha");
    assert_eq!(app.transcript_search.hits.len(), 2);
    assert_eq!(app.transcript_search.hits[1].source, Source::Notice);

    // Narrow to "alpha b" synchronously so current generation is already applied.
    transcript_search::open_with_query(&mut app, "alpha b");
    assert_eq!(app.transcript_search.hits.len(), 1);
    assert!(!app.transcript_search.searching);
    let current_gen = app.transcript_search.generation;
    let index = Arc::clone(app.transcript_search.index.as_ref().unwrap());
    let stale_hits = index.query("alpha");

    // Out-of-order arrival of an earlier query generation must be ignored cleanly.
    transcript_search::apply_event(
        &mut app,
        Event {
            was_build: false,
            generation: current_gen.wrapping_sub(1),
            index,
            query: "alpha".to_owned(),
            hits: stale_hits,
        },
    );
    assert!(!app.transcript_search.searching);
    assert_eq!(app.transcript_search.hits.len(), 1);
    assert_eq!(app.transcript_search.applied_query, "alpha b");
}

#[test]
fn a_plan_change_rebuilds_the_index_for_the_goal_title() {
    let mut app = App::default();
    app.session.startup_config.active_model = "model".to_owned();
    let unread = super::worker::index_revision(&app);
    assert_eq!(
        crate::usage_limit::goal_stop_title(),
        "Goal stopped: no credit left"
    );
    app.whoami.store(
        "model".to_owned(),
        crate::post_ready::AccountReads {
            identity: serde_json::Value::Null,
            account: json!({"plan": {"kind": "chat"}}),
            auth: None,
        },
    );
    assert_ne!(super::worker::index_revision(&app), unread);
    assert_eq!(
        crate::usage_limit::goal_stop_title(),
        "Goal stopped: out of usage",
        "the index is built under the plan it is keyed by"
    );
}
