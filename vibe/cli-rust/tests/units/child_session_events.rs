//! Child-session notifications stay isolated from root session state.

use serde_json::json;
use vibe_rs::app::Status;
use vibe_rs::event_handler;
use vibe_rs::server::{ClientCapabilities, Notification};

use crate::support::{stub, with_status};

#[test]
fn child_session_updated_and_handoffs_do_not_clobber_root_session() {
    let mut app = with_status(Status::Ready);
    app.session.session_id = Some("root-1".to_owned());
    app.terminal_notifier.set_default_title("Root Title");

    let child_updated = Notification {
        method: "session/updated".to_owned(),
        params: json!({
            "sessionId": "child-1",
            "patch": [
                {"op": "replace", "path": "/title", "value": "Child Title"},
                {"op": "replace", "path": "/worktree", "value": {"path": "/tmp/child-wt", "branch": "child-br"}},
            ],
        }),
    };
    event_handler::apply_notification(&mut app, &stub(), &child_updated);
    assert_eq!(app.session.session_id.as_deref(), Some("root-1"));
    assert_eq!(app.session.worktree, None);

    let child_compacted = Notification {
        method: "session/compacted".to_owned(),
        params: json!({
            "sessionId": "child-1-compacted",
            "oldSessionId": "child-1",
        }),
    };
    event_handler::apply_notification(&mut app, &stub(), &child_compacted);
    assert_eq!(app.session.session_id.as_deref(), Some("root-1"));

    let child_cleared = Notification {
        method: "session/contextCleared".to_owned(),
        params: json!({
            "sessionId": "child-1-cleared",
            "oldSessionId": "child-1",
            "state": {
                "eventId": 1,
                "session": {"id": "child-1-cleared"},
                "history": [],
            },
        }),
    };
    event_handler::apply_notification(&mut app, &stub(), &child_cleared);
    assert_eq!(app.session.session_id.as_deref(), Some("root-1"));
}

#[test]
fn client_capabilities_serializes_child_session_events_only_when_true() {
    let default_val = serde_json::to_value(ClientCapabilities::default()).unwrap();
    assert!(default_val.get("childSessionEvents").is_none());

    let interactive = ClientCapabilities {
        child_session_events: true,
        ..Default::default()
    };
    assert_eq!(
        serde_json::to_value(interactive).unwrap()["childSessionEvents"],
        json!(true)
    );
}
