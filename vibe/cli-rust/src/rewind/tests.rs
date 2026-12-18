use super::*;
use crate::input_modes::InputMode;

fn client() -> Arc<Client> {
    Arc::new(Client::stub())
}

const REWIND_STOP: Step = Step::StopProcesses(PendingStop::Rewind { inplace: false });
const SUMMARY_STOP: Step = Step::StopProcesses(PendingStop::Summarize {
    scope: summary::Scope::UpToHere,
});

/// Every message role in the transcript, in order.
fn roles(app: &App) -> Vec<String> {
    app.view
        .transcript
        .lines()
        .filter_map(|line| match line.entry {
            crate::server::HistoryEntry::Message(message) => Some(message.role.clone()),
            _ => None,
        })
        .collect()
}

fn selected(app: &mut App, has_file_changes: bool) {
    select_message(app, has_file_changes, true);
}

fn select_message(app: &mut App, has_file_changes: bool, has_earlier: bool) {
    apply_event(
        app,
        &client(),
        Event::Selected {
            entry_index: 0,
            entry_id: "entry-1".into(),
            preview: "fix the parser".into(),
            has_file_changes,
            has_earlier,
        },
    );
}

fn key(code: crossterm::event::KeyCode) -> crossterm::event::KeyEvent {
    crossterm::event::KeyEvent::new(code, crossterm::event::KeyModifiers::NONE)
}

#[test]
fn the_action_step_offers_a_restore_only_when_files_changed() {
    let mut app = App::default();
    selected(&mut app, true);
    assert_eq!(options(&app).len(), 4);
    selected(&mut app, false);
    assert_eq!(
        options(&app),
        [
            "Edit message from here",
            "Summarize from here",
            "Summarize up to here"
        ]
    );
}

#[test]
fn the_first_message_has_nothing_to_summarize_up_to() {
    let mut app = App::default();
    select_message(&mut app, false, false);
    assert_eq!(
        options(&app),
        ["Edit message from here", "Summarize from here"]
    );
}

#[test]
fn a_goal_start_offers_no_summary() {
    let mut app = App::default();
    app.view.transcript.add(&serde_json::json!({"entry": {
        "id": "goal-set-1",
        "type": "notice",
        "level": "info",
        "message": "Goal set",
        "detail": {"kind": "goal", "event": "set", "goalId": "g1", "status": "active"},
    }}));
    apply_event(
        &mut app,
        &client(),
        Event::Selected {
            entry_index: 0,
            entry_id: "goal-set-1".into(),
            preview: "/goal Ship it".into(),
            has_file_changes: false,
            has_earlier: true,
        },
    );
    assert_eq!(options(&app), ["Edit message from here"]);
}

#[test]
fn keys_on_a_summarize_option_type_its_instructions() {
    let mut app = App::default();
    selected(&mut app, false);
    navigate(&mut app, true);
    for code in [KeyCode::Char('k'), KeyCode::Char('q'), KeyCode::Char('1')] {
        assert!(summary::edit_instructions(&mut app, &key(code)));
    }
    assert!(summary::edit_instructions(
        &mut app,
        &key(KeyCode::Backspace)
    ));
    assert!(app.rewind.open);
    assert_eq!(app.rewind.list.selected(), 1);
    assert_eq!(app.rewind.instructions, "kq");
    assert_eq!(summary::highlighted(&app), Some(summary::Scope::FromHere));
    navigate(&mut app, true);
    assert_eq!(summary::highlighted(&app), Some(summary::Scope::UpToHere));
    navigate(&mut app, true);
    assert!(!summary::edit_instructions(
        &mut app,
        &key(KeyCode::Char('x'))
    ));
}

#[test]
fn modified_letters_on_a_summarize_option_type_nothing() {
    let mut app = App::default();
    selected(&mut app, false);
    navigate(&mut app, true);
    for modifiers in [
        crossterm::event::KeyModifiers::CONTROL,
        crossterm::event::KeyModifiers::ALT,
        crossterm::event::KeyModifiers::SUPER,
    ] {
        let chord = KeyEvent::new(KeyCode::Char('c'), modifiers);
        assert!(!summary::edit_instructions(&mut app, &chord));
    }
    assert!(app.rewind.instructions.is_empty());
}

#[test]
fn a_new_selection_clears_the_instructions() {
    let mut app = App::default();
    selected(&mut app, false);
    app.rewind.instructions = "keep the paths".into();
    selected(&mut app, false);
    assert!(app.rewind.instructions.is_empty());
}

#[test]
fn navigation_wraps_around_the_current_step() {
    let mut app = App::default();
    selected(&mut app, true);
    navigate(&mut app, true);
    assert_eq!(app.rewind.list.selected(), 1);
    navigate(&mut app, true);
    assert_eq!(app.rewind.list.selected(), 2);
    navigate(&mut app, true);
    assert_eq!(app.rewind.list.selected(), 3);
    navigate(&mut app, true);
    assert_eq!(app.rewind.list.selected(), 0);
    navigate(&mut app, false);
    assert_eq!(app.rewind.list.selected(), 3);
}

#[test]
fn a_new_selection_reopens_on_the_action_step() {
    let mut app = App::default();
    selected(&mut app, true);
    app.rewind.step = Step::Persistence;
    app.rewind.restore_files = true;
    app.rewind.list.highlight(1);
    selected(&mut app, true);
    assert!(app.rewind.open);
    assert_eq!(app.rewind.step, Step::Action);
    assert!(!app.rewind.restore_files);
    assert_eq!(app.rewind.list.selected(), 0);
    assert_eq!(app.view.scroll_to_entry, Some(0));
}

fn notice_text(app: &App) -> Option<&str> {
    app.overlays.notice.as_ref().map(|n| n.text.as_str())
}

#[test]
fn a_failure_with_the_panel_still_open_shows_only_a_notice() {
    let mut app = App::default();
    selected(&mut app, false);
    apply_event(&mut app, &client(), Event::Failed("boom".into()));
    assert!(app.rewind.open);
    assert!(roles(&app).is_empty());
    assert_eq!(notice_text(&app), Some("boom"));
}

#[test]
fn a_failed_read_leaves_rewind_mode_when_nothing_is_highlighted() {
    let mut app = App::default();
    apply_event(&mut app, &client(), Event::Failed("boom".into()));
    assert!(!app.rewind.open);
    assert!(roles(&app).is_empty());
    assert_eq!(notice_text(&app), Some("boom"));
}

#[test]
fn a_done_rewind_restores_the_message_into_the_composer() {
    let mut app = App::default();
    app.session.session_id = Some("old-session-id".into());
    selected(&mut app, false);
    let state = serde_json::json!({
        "eventId": 3,
        "session": {"id": "new-session-id"},
        "history": [],
    });
    apply_event(
        &mut app,
        &client(),
        Event::Done {
            entry_id: "entry-1".into(),
            message: "fix the parser".into(),
            restore_errors: vec!["Failed to restore file: a.py".into()],
            old_session_id: "old-session-id".into(),
            inplace: false,
            state: Box::new(serde_json::from_value(state).expect("state")),
        },
    );
    assert!(!app.rewind.open);
    assert_eq!(app.chat_input.input, "fix the parser");
    assert_eq!(app.chat_input.cursor, "fix the parser".len());
    assert_eq!(app.session.session_id.as_deref(), Some("new-session-id"));
    // The fork notice and the restore warning are the only entries left after the rebuild.
    assert_eq!(app.view.transcript.lines().count(), 2);
    assert_eq!(roles(&app), ["command_warning"]);
}

fn done(app: &mut App, message: &str) {
    app.session.session_id = Some("session-id".into());
    selected(app, false);
    let state = serde_json::json!({"eventId": 3, "session": {"id": "session-id"}, "history": []});
    apply_event(
        app,
        &client(),
        Event::Done {
            entry_id: "entry-1".into(),
            message: message.into(),
            restore_errors: Vec::new(),
            old_session_id: "session-id".into(),
            inplace: true,
            state: Box::new(serde_json::from_value(state).expect("state")),
        },
    );
}

#[test]
fn a_done_rewind_to_a_skill_reloads_it_in_slash_mode_with_it_selected() {
    let mut app = App::default();
    app.completion.skills = vec![crate::skill::Skill::new("code-review", "Review.")];
    done(&mut app, "/code-review");
    assert_eq!(app.chat_input.mode, InputMode::Slash);
    assert_eq!(app.chat_input.cursor, "code-review".len());
    let entry = &app.completion.entries[app.completion.selected];
    assert_eq!(entry.label, "/code-review");
    assert!(!app.completion.entries.iter().any(|e| e.label == "/help"));
}

#[test]
fn a_done_rewind_to_a_literal_slash_message_reloads_it_as_a_prompt() {
    let mut app = App::default();
    done(&mut app, "/config");
    assert_eq!(app.chat_input.mode, InputMode::Prompt);
    assert_eq!(app.chat_input.input, "/config");
    assert!(app.completion.entries.is_empty());
}

#[test]
fn a_done_rewind_ending_on_a_mention_keeps_completions_closed() {
    let mut app = App::default();
    app.completion.skills = vec![crate::skill::Skill::new("code-review", "Review.")];
    done(&mut app, "please run /code-review");
    assert_eq!(app.chat_input.cursor, "please run /code-review".len());
    assert!(app.completion.entries.is_empty());
}

#[test]
fn a_done_rewind_for_a_session_left_meanwhile_is_ignored_but_unlocks_the_panel() {
    let mut app = App::default();
    app.session.session_id = Some("other-session".into());
    app.rewind.sending = true;
    let state = serde_json::json!({"eventId": 3, "session": {"id": "session-id"}, "history": []});
    apply_event(
        &mut app,
        &client(),
        Event::Done {
            entry_id: "entry-1".into(),
            message: "hello".into(),
            restore_errors: Vec::new(),
            old_session_id: "session-id".into(),
            inplace: true,
            state: Box::new(serde_json::from_value(state).expect("state")),
        },
    );
    assert_eq!(app.session.session_id.as_deref(), Some("other-session"));
    assert!(app.chat_input.input.is_empty());
    assert!(!app.rewind.sending);
}

/// The summary in flight on `session_id`, or one no longer in flight.
fn summarizing(app: &App, session_id: &str) -> crate::operation::Operation {
    crate::operation::Operation {
        kind: crate::operation::Kind::Summarize,
        session_id: session_id.into(),
        ticket: app.operation.as_ref().map_or(0, |op| op.ticket),
        turn_id: None,
        overdue: false,
    }
}

fn summarized(app: &mut App, state: Result<serde_json::Value, String>) {
    summarized_with(app, summary::Scope::FromHere, state);
}

fn summarized_with(app: &mut App, scope: summary::Scope, state: Result<serde_json::Value, String>) {
    let operation = crate::operation::begin(app, crate::operation::Kind::Summarize)
        .unwrap_or_else(|| summarizing(app, "session-id"));
    local::add_progress_status(
        &mut app.view.transcript,
        "status-1",
        "Summarizing conversation...",
    );
    apply_event(
        app,
        &client(),
        Event::Summarized {
            status_id: "status-1".into(),
            operation,
            scope,
            state: state.map(|state| Box::new(serde_json::from_value(state).expect("state"))),
        },
    );
}

fn a_todo() -> crate::todo_tracker::TodoItem {
    crate::todo_tracker::TodoItem {
        id: "1".into(),
        content: "Fix the bug".into(),
        status: crate::todo_tracker::TodoStatus::InProgress,
    }
}

fn summary_state() -> serde_json::Value {
    serde_json::json!({"eventId": 3, "session": {"id": "session-id"}, "history": []})
}

#[test]
fn a_summary_up_to_here_keeps_the_todo_list_the_later_turns_kept() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    app.todo_tracker.record(vec![a_todo()]);
    summarized_with(&mut app, summary::Scope::UpToHere, Ok(summary_state()));
    assert_eq!(app.todo_tracker.todos(), [a_todo()]);
}

#[test]
fn a_summary_from_here_drops_the_todo_list_like_a_rewind() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    app.todo_tracker.record(vec![a_todo()]);
    summarized_with(&mut app, summary::Scope::FromHere, Ok(summary_state()));
    assert!(app.todo_tracker.todos().is_empty());
}

#[test]
fn a_done_summary_rebuilds_the_history_and_leaves_the_composer_empty() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    let checkpoint = serde_json::json!({
        "id": "checkpoint-summary-entry-1",
        "type": "checkpoint",
        "kind": "summary",
        "message": "Conversation summarized",
        "details": {"entryId": "entry-1", "summary": "Found the bug."},
    });
    let state = serde_json::json!({
        "eventId": 3,
        "session": {"id": "session-id"},
        "history": [checkpoint],
    });
    summarized(&mut app, Ok(state));
    assert!(!crate::operation::compacting(&app));
    assert!(app.chat_input.input.is_empty());
    assert!(
        roles(&app).is_empty(),
        "the status row is gone: {:?}",
        roles(&app)
    );
    assert!(app
        .view
        .transcript
        .is_expandable("checkpoint-summary-entry-1"));
}

#[test]
fn a_stale_summary_reply_neither_rebuilds_nor_ends_the_newer_summary() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    let older = crate::operation::begin(&mut app, crate::operation::Kind::Summarize).expect("free");
    app.operation = None;
    let newer = crate::operation::begin(&mut app, crate::operation::Kind::Summarize).expect("free");
    app.rewind.sending = true;
    local::add_progress_status(&mut app.view.transcript, "status-2", "Summarizing...");
    let state = serde_json::from_value(summary_state()).expect("state");
    apply_event(
        &mut app,
        &client(),
        Event::Summarized {
            status_id: "status-1".into(),
            operation: older,
            scope: summary::Scope::FromHere,
            state: Ok(Box::new(state)),
        },
    );
    assert_eq!(app.operation, Some(newer));
    assert!(app.rewind.sending);
    assert!(
        app.view.transcript.entry_raw("status-2").is_some(),
        "no rebuild"
    );
}

#[test]
fn a_failed_summary_settles_its_status_row_on_the_error() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    summarized(
        &mut app,
        Err("Could not summarize the conversation: boom".into()),
    );
    assert!(!crate::operation::compacting(&app));
    let raw = app
        .view
        .transcript
        .entry_raw("status-1")
        .expect("status row");
    assert_eq!(
        raw["content"][0]["text"],
        "Error: Could not summarize the conversation: boom"
    );
    assert_eq!(raw["generationStatus"], "completed");
}

/// The refusal `vibe/app_server/_harness_errors.py` builds from the harness's `background_processes_running`.
fn refusal(reason: &str) -> crate::server::RpcError {
    serde_json::from_value(serde_json::json!({
        "code": "conflict",
        "message": "Cannot rewind yet.",
        "data": {
            "harnessCode": reason,
            "reason": reason,
            "details": {
                "reason": reason,
                "processes": [
                    {"process_id": "process-a", "command": "sleep 30"},
                    {"process_id": "process-b", "command": "npm run dev"},
                ],
            },
        },
    }))
    .expect("rpc error")
}

#[test]
fn only_a_background_processes_refusal_names_its_commands() {
    let commands = stop::running_commands(&refusal("background_processes_running"));
    assert_eq!(
        commands.as_deref(),
        Some(&["sleep 30".to_owned(), "npm run dev".to_owned()][..])
    );
    assert_eq!(stop::running_commands(&refusal("turn_conflict")), None);
    let bare: crate::server::RpcError =
        serde_json::from_value(serde_json::json!({"code": "conflict", "message": "busy"}))
            .expect("rpc error");
    assert_eq!(stop::running_commands(&bare), None);
}

fn processes_running(app: &mut App, entry_id: &str) {
    apply_event(
        app,
        &client(),
        Event::ProcessesRunning {
            entry_id: entry_id.into(),
            inplace: false,
            commands: vec!["sleep 30".into()],
            message: "Cannot rewind yet.".into(),
        },
    );
}

#[test]
fn a_rewind_refused_for_running_processes_asks_to_stop_them() {
    let mut app = App::default();
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    processes_running(&mut app, "entry-1");
    assert_eq!(app.rewind.step, REWIND_STOP);
    assert_eq!(app.rewind.processes, ["sleep 30"]);
    assert_eq!(options(&app), ["Stop them and rewind"]);
    assert_eq!(notice_text(&app), None);
}

#[test]
fn escape_from_the_stop_step_goes_back_to_the_refused_choice() {
    let mut app = App::default();
    let client = Arc::new(Client::stub());
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    processes_running(&mut app, "entry-1");
    handle_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Esc, crossterm::event::KeyModifiers::NONE),
    );
    assert!(app.rewind.open);
    assert_eq!(app.rewind.step, Step::Persistence);
    assert_eq!(app.rewind.list.selected(), 1);
    assert!(app.rewind.processes.is_empty());
    assert_eq!(notice_text(&app), None);
}

#[test]
fn a_running_processes_refusal_the_panel_moved_on_from_shows_the_reason() {
    let mut app = App::default();
    selected(&mut app, false);
    processes_running(&mut app, "entry-0");
    assert_eq!(app.rewind.step, Step::Action);
    assert_eq!(notice_text(&app), Some("Cannot rewind yet."));
    let mut closed = App::default();
    processes_running(&mut closed, "entry-1");
    assert!(!closed.rewind.open);
    assert_eq!(notice_text(&closed), Some("Cannot rewind yet."));
}

#[test]
fn a_highlight_answered_while_stopping_keeps_the_stop_step() {
    let mut app = App::default();
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    processes_running(&mut app, "entry-1");
    app.rewind.sending = true;
    apply_event(
        &mut app,
        &client(),
        Event::Selected {
            entry_index: 0,
            entry_id: "entry-0".into(),
            preview: "an earlier message".into(),
            has_file_changes: false,
            has_earlier: false,
        },
    );
    assert_eq!(app.rewind.step, REWIND_STOP);
    assert_eq!(app.rewind.entry_id.as_deref(), Some("entry-1"));
}

#[test]
fn a_highlight_answered_on_the_stop_offer_keeps_the_offer() {
    let mut app = App::default();
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    processes_running(&mut app, "entry-1");
    apply_event(
        &mut app,
        &client(),
        Event::Selected {
            entry_index: 0,
            entry_id: "entry-0".into(),
            preview: "an earlier message".into(),
            has_file_changes: false,
            has_earlier: false,
        },
    );
    assert_eq!(app.rewind.step, REWIND_STOP);
    assert_eq!(app.rewind.entry_id.as_deref(), Some("entry-1"));
    assert_eq!(app.rewind.processes, ["sleep 30"]);
}

#[test]
fn left_and_right_leave_the_stop_offer_alone() {
    let mut app = App::default();
    let client = Arc::new(Client::stub());
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    processes_running(&mut app, "entry-1");
    for code in [KeyCode::Left, KeyCode::Right] {
        handle_key(
            &mut app,
            &client,
            KeyEvent::new(code, crossterm::event::KeyModifiers::NONE),
        );
    }
    assert_eq!(app.rewind.step, REWIND_STOP);
    assert_eq!(app.rewind.entry_id.as_deref(), Some("entry-1"));
    assert_eq!(app.rewind.processes, ["sleep 30"]);
}

fn enter(app: &mut App, client: &Arc<Client>) {
    handle_key(
        app,
        client,
        KeyEvent::new(KeyCode::Enter, crossterm::event::KeyModifiers::NONE),
    );
}

/// Every `session/rewind` written to `frames` so far.
fn rewinds_sent(frames: &mut tokio::sync::mpsc::UnboundedReceiver<serde_json::Value>) -> usize {
    std::iter::from_fn(|| frames.try_recv().ok())
        .filter(|frame| frame["method"] == crate::server::method::SESSION_REWIND)
        .count()
}

#[tokio::test]
async fn a_second_enter_sends_no_second_rewind_while_the_first_is_on_its_way() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;

    enter(&mut app, &client);
    enter(&mut app, &client);
    crate::clock::sleep_real(std::time::Duration::from_millis(50)).await;

    assert!(app.rewind.sending);
    assert_eq!(rewinds_sent(&mut frames), 1);
}

#[tokio::test]
async fn the_stop_offer_sends_no_second_stop_while_the_first_is_on_its_way() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    processes_running(&mut app, "entry-1");

    enter(&mut app, &client);
    enter(&mut app, &client);
    crate::clock::sleep_real(std::time::Duration::from_millis(50)).await;

    assert!(app.rewind.sending);
    assert_eq!(rewinds_sent(&mut frames), 1);
}

#[test]
fn the_refusal_of_the_rewind_on_its_way_offers_the_stop_and_unlocks_the_panel() {
    let mut app = App::default();
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    app.rewind.sending = true;
    processes_running(&mut app, "entry-1");
    assert!(!app.rewind.sending);
    assert_eq!(app.rewind.step, REWIND_STOP);
    assert_eq!(notice_text(&app), None);
}

#[test]
fn a_failed_rewind_unlocks_the_panel() {
    let mut app = App::default();
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    app.rewind.sending = true;
    apply_event(&mut app, &client(), Event::Failed("Cannot rewind.".into()));
    assert!(!app.rewind.sending);
    assert!(app.rewind.open);
    assert_eq!(app.rewind.step, Step::Persistence);
}

#[tokio::test]
async fn the_panel_does_not_reopen_while_the_rewind_it_sent_is_on_its_way() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;

    enter(&mut app, &client);
    handle_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Char('q'), crossterm::event::KeyModifiers::NONE),
    );
    assert!(!app.rewind.open);
    start(&mut app, &client);
    crate::clock::sleep_real(std::time::Duration::from_millis(50)).await;

    assert!(app.rewind.sending);
    assert_eq!(notice_text(&app), Some("Wait for the rewind to finish."));
    assert_eq!(rewinds_sent(&mut frames), 1);
}

#[tokio::test]
async fn the_panel_does_not_reopen_while_the_summary_it_sent_is_on_its_way() {
    let (client, _frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    selected(&mut app, false);
    navigate(&mut app, true);

    enter(&mut app, &client);
    assert!(!app.rewind.open);
    // The highlight's read answered after the summary left.
    selected(&mut app, false);
    select_entry(&mut app, &client, "entry-1");

    assert!(!app.rewind.open);
    assert!(app.rewind.sending);
    assert_eq!(notice_text(&app), Some("Wait for the rewind to finish."));
    summarized(&mut app, Err("boom".into()));
    assert!(!app.rewind.sending);
}

/// The answer to a summary refused for running processes, its status row mounted as `summarize` does.
fn summary_refused(app: &mut App, old_session_id: &str, instructions: &str) {
    local::add_progress_status(
        &mut app.view.transcript,
        "status-1",
        "Summarizing conversation...",
    );
    apply_event(
        app,
        &client(),
        Event::SummaryProcessesRunning {
            status_id: "status-1".into(),
            operation: summarizing(app, old_session_id),
            refused: Box::new(summary::Refused {
                target: target::Target {
                    entry_id: "entry-1".into(),
                    preview: "fix the parser".into(),
                    has_file_changes: false,
                    has_earlier: true,
                },
                scope: summary::Scope::UpToHere,
                instructions: instructions.into(),
            }),
            commands: vec!["sleep 30".into()],
            message: "Cannot summarize yet.".into(),
        },
    );
}

#[test]
fn a_summary_refused_for_running_processes_reopens_the_panel_on_the_stop_offer() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    app.rewind.sending = true;
    crate::operation::begin(&mut app, crate::operation::Kind::Summarize);
    summary_refused(&mut app, "session-id", "keep the API");
    assert!(app.rewind.open);
    assert!(!app.rewind.sending);
    assert!(!crate::operation::compacting(&app));
    assert_eq!(app.rewind.step, SUMMARY_STOP);
    assert_eq!(app.rewind.entry_id.as_deref(), Some("entry-1"));
    assert_eq!(app.rewind.processes, ["sleep 30"]);
    assert_eq!(options(&app), ["Stop them and summarize"]);
    assert_eq!(app.rewind.instructions, "keep the API");
    assert!(
        app.view.transcript.entry_raw("status-1").is_none(),
        "the stop offer replaces the status row, as for a rewind"
    );
}

#[test]
fn escape_from_the_summary_stop_offer_goes_back_to_the_refused_option_and_its_instructions() {
    let mut app = App::default();
    let client = Arc::new(Client::stub());
    app.session.session_id = Some("session-id".into());
    summary_refused(&mut app, "session-id", "keep the API");
    handle_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Esc, crossterm::event::KeyModifiers::NONE),
    );
    assert!(app.rewind.open);
    assert_eq!(app.rewind.step, Step::Action);
    assert_eq!(summary::highlighted(&app), Some(summary::Scope::UpToHere));
    assert_eq!(app.rewind.instructions, "keep the API");
    assert!(app.rewind.processes.is_empty());
    assert!(roles(&app).is_empty(), "no status row: {:?}", roles(&app));
    assert_eq!(
        options(&app),
        [
            "Edit message from here",
            "Summarize from here",
            "Summarize up to here"
        ]
    );
}

#[test]
fn a_summary_refusal_while_the_panel_is_open_settles_its_status_row_on_the_refusal() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    selected(&mut app, false);
    summary_refused(&mut app, "session-id", "");
    assert_eq!(app.rewind.step, Step::Action);
    let raw = app
        .view
        .transcript
        .entry_raw("status-1")
        .expect("status row");
    assert_eq!(raw["content"][0]["text"], "Error: Cannot summarize yet.");
}

#[test]
fn a_summary_refusal_while_a_turn_runs_settles_its_status_row_instead_of_offering_the_stop() {
    for taking_back in [false, true] {
        let mut app = App::default();
        app.session.session_id = Some("session-id".into());
        if taking_back {
            app.session.taking_back = true;
        } else {
            app.set_status(Status::Generating {
                since: crate::clock::now(),
            });
        }
        app.rewind.sending = true;
        crate::operation::begin(&mut app, crate::operation::Kind::Summarize);
        summary_refused(&mut app, "session-id", "keep the API");
        assert!(!app.rewind.open);
        assert!(!app.rewind.sending);
        assert!(!crate::operation::compacting(&app));
        assert!(!matches!(app.rewind.step, Step::StopProcesses(_)));
        let raw = app
            .view
            .transcript
            .entry_raw("status-1")
            .expect("status row");
        assert_eq!(raw["content"][0]["text"], "Error: Cannot summarize yet.");
    }
}

/// Press Enter on the stop offer while a turn runs: nothing is sent and the offer stays.
async fn enter_on_the_stop_offer_while_a_turn_runs(app: &mut App) {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    app.set_status(Status::Generating {
        since: crate::clock::now(),
    });

    enter(app, &client);
    crate::clock::sleep_real(std::time::Duration::from_millis(50)).await;

    assert!(app.rewind.open);
    assert!(matches!(app.rewind.step, Step::StopProcesses(_)));
    assert!(!app.rewind.sending);
    assert_eq!(std::iter::from_fn(|| frames.try_recv().ok()).count(), 0);
}

#[tokio::test]
async fn the_summary_stop_offer_sends_nothing_while_a_turn_runs() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    summary_refused(&mut app, "session-id", "");
    enter_on_the_stop_offer_while_a_turn_runs(&mut app).await;
    assert_eq!(
        notice_text(&app),
        Some("Wait for the current job to finish to summarize.")
    );
}

#[tokio::test]
async fn the_rewind_stop_offer_sends_nothing_while_a_turn_runs() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    processes_running(&mut app, "entry-1");
    enter_on_the_stop_offer_while_a_turn_runs(&mut app).await;
    assert_eq!(
        notice_text(&app),
        Some("Wait for the current job to finish to rewind.")
    );
}

#[tokio::test]
async fn a_summarize_option_sends_nothing_while_a_turn_runs() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    summary_refused(&mut app, "session-id", "keep the API");
    handle_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Esc, crossterm::event::KeyModifiers::NONE),
    );
    app.set_status(Status::Generating {
        since: crate::clock::now(),
    });

    enter(&mut app, &client);
    crate::clock::sleep_real(std::time::Duration::from_millis(50)).await;

    assert!(app.rewind.open);
    assert_eq!(summary::highlighted(&app), Some(summary::Scope::UpToHere));
    assert_eq!(app.rewind.instructions, "keep the API");
    assert_eq!(std::iter::from_fn(|| frames.try_recv().ok()).count(), 0);
    assert_eq!(
        notice_text(&app),
        Some("Wait for the current job to finish to summarize.")
    );
}

#[tokio::test]
async fn the_persistence_step_sends_no_rewind_while_a_turn_runs() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    app.set_status(Status::Generating {
        since: crate::clock::now(),
    });

    enter(&mut app, &client);
    crate::clock::sleep_real(std::time::Duration::from_millis(50)).await;

    assert!(app.rewind.open);
    assert!(!app.rewind.sending);
    assert_eq!(rewinds_sent(&mut frames), 0);
    assert_eq!(
        notice_text(&app),
        Some("Wait for the current job to finish to rewind.")
    );
}

#[test]
fn a_summary_refused_for_running_processes_scrolls_to_its_message() {
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    for (id, text) in [("entry-0", "hi"), ("entry-1", "fix the parser")] {
        app.view.transcript.add(&serde_json::json!({"entry": {
            "id": id,
            "type": "message",
            "role": "user",
            "content": [{"type": "text", "text": text}],
        }}));
    }
    summary_refused(&mut app, "session-id", "");
    assert_eq!(app.view.scroll_to_entry, Some(1));
}

#[test]
fn a_summary_refusal_for_a_session_left_meanwhile_only_settles_its_status_row() {
    let mut app = App::default();
    app.session.session_id = Some("another-session".into());
    app.rewind.sending = true;
    summary_refused(&mut app, "session-id", "");
    assert!(!app.rewind.open);
    assert!(!app.rewind.sending);
    assert!(!matches!(app.rewind.step, Step::StopProcesses(_)));
    let raw = app
        .view
        .transcript
        .entry_raw("status-1")
        .expect("status row");
    assert_eq!(raw["content"][0]["text"], "Error: Cannot summarize yet.");
}

#[tokio::test]
async fn the_summary_stop_offer_sends_the_summary_again_stopping_processes() {
    let (client, mut frames) = Client::stub_silent();
    let client = Arc::new(client);
    let mut app = App::default();
    app.session.session_id = Some("session-id".into());
    summary_refused(&mut app, "session-id", "keep the API ");

    enter(&mut app, &client);
    crate::clock::sleep_real(std::time::Duration::from_millis(50)).await;

    assert!(!app.rewind.open);
    assert!(app.rewind.sending);
    let summaries: Vec<serde_json::Value> = std::iter::from_fn(|| frames.try_recv().ok())
        .filter(|frame| frame["method"] == crate::server::method::SESSION_REWIND_SUMMARIZE)
        .collect();
    let [summary] = &summaries[..] else {
        panic!("one summary sent: {summaries:?}");
    };
    assert_eq!(
        summary["params"],
        serde_json::json!({
            "sessionId": "session-id",
            "entryId": "entry-1",
            "scope": "up_to_here",
            "extraInstructions": "keep the API",
            "stopBackgroundProcesses": true,
        })
    );
}

#[test]
fn a_failed_highlight_read_keeps_the_panel_locked() {
    let mut app = App::default();
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    app.rewind.sending = true;
    apply_event(&mut app, &client(), Event::ReadFailed("read failed".into()));
    assert!(app.rewind.sending);
    assert_eq!(notice_text(&app), Some("read failed"));
}
