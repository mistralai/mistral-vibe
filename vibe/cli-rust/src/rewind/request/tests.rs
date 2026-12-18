use super::*;

fn state(id: &str) -> Value {
    serde_json::json!({"eventId": 7, "session": {"id": id}, "history": []})
}

#[test]
fn done_reads_the_rewind_response() {
    let result = serde_json::json!({
        "message": "hello",
        "restoreErrors": ["Failed to restore file: a.py"],
        "restoredPaths": ["a.py"],
        "state": state("new-session"),
    });
    let Event::Done {
        entry_id,
        message,
        restore_errors,
        old_session_id,
        inplace,
        state,
    } = done(result, "entry".into(), "old-session".into(), false)
    else {
        panic!("expected a done event");
    };
    assert_eq!(entry_id, "entry");
    assert_eq!(message, "hello");
    assert_eq!(restore_errors, ["Failed to restore file: a.py"]);
    assert_eq!(old_session_id, "old-session");
    assert!(!inplace);
    assert_eq!(state.session.id, "new-session");
}

#[test]
fn done_fails_without_state() {
    let result = serde_json::json!({"message": "hello"});
    assert!(matches!(
        done(result, "entry".into(), "old".into(), true),
        Event::Failed(_)
    ));
}

/// A refusal for running processes, as `vibe/app_server/_harness_errors.py` builds it.
fn processes_refusal() -> RpcError {
    serde_json::from_value(serde_json::json!({
        "code": "conflict",
        "message": "Cannot summarize yet.",
        "data": {
            "reason": "background_processes_running",
            "details": {"processes": [{"process_id": "process-a", "command": "sleep 30"}]},
        },
    }))
    .expect("rpc error")
}

#[test]
fn a_rewind_refused_for_running_processes_offers_to_stop_them_only_once() {
    let offer = rewind_refused(processes_refusal(), "entry".into(), true, false);
    assert!(matches!(
        offer,
        Event::ProcessesRunning { inplace: true, .. }
    ));
    let again = rewind_refused(processes_refusal(), "entry".into(), true, true);
    assert!(matches!(again, Event::Failed(message) if message == "Cannot summarize yet."));
}

#[test]
fn a_summary_refused_for_running_processes_offers_to_stop_them_only_once() {
    let refused = || Refused {
        target: super::super::target::Target {
            entry_id: "entry".into(),
            preview: "fix the parser".into(),
            has_file_changes: false,
            has_earlier: true,
        },
        scope: super::super::summary::Scope::FromHere,
        instructions: String::new(),
    };
    let refuse = |stop_processes| {
        summary_refused(
            processes_refusal(),
            "status".into(),
            Operation {
                kind: crate::operation::Kind::Summarize,
                session_id: "session".into(),
                ticket: 1,
                turn_id: None,
                overdue: false,
            },
            refused(),
            stop_processes,
        )
    };
    assert!(matches!(
        refuse(false),
        Event::SummaryProcessesRunning { .. }
    ));
    assert!(matches!(
        refuse(true),
        Event::Summarized { state: Err(message), .. } if message == "Cannot summarize yet."
    ));
}
