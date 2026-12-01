use super::*;
use crate::input_modes::InputMode;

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
    apply_event(
        app,
        Event::Selected {
            entry_index: 0,
            entry_id: "entry-1".into(),
            preview: "fix the parser".into(),
            has_file_changes,
        },
    );
}

#[test]
fn the_action_step_offers_a_restore_only_when_files_changed() {
    let mut app = App::default();
    selected(&mut app, true);
    assert_eq!(options(&app).len(), 2);
    selected(&mut app, false);
    assert_eq!(options(&app), ["Edit message from here"]);
}

#[test]
fn navigation_wraps_around_the_current_step() {
    let mut app = App::default();
    selected(&mut app, true);
    navigate(&mut app, true);
    assert_eq!(app.rewind.list.selected(), 1);
    navigate(&mut app, true);
    assert_eq!(app.rewind.list.selected(), 0);
    navigate(&mut app, false);
    assert_eq!(app.rewind.list.selected(), 1);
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
    apply_event(&mut app, Event::Failed("boom".into()));
    assert!(app.rewind.open);
    assert!(roles(&app).is_empty());
    assert_eq!(notice_text(&app), Some("boom"));
}

#[test]
fn a_failed_read_leaves_rewind_mode_when_nothing_is_highlighted() {
    let mut app = App::default();
    apply_event(&mut app, Event::Failed("boom".into()));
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
    assert_eq!(app.rewind.step, Step::StopProcesses);
    assert_eq!(app.rewind.processes, ["sleep 30"]);
    assert!(!app.rewind.inplace);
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
        Event::Selected {
            entry_index: 0,
            entry_id: "entry-0".into(),
            preview: "an earlier message".into(),
            has_file_changes: false,
        },
    );
    assert_eq!(app.rewind.step, Step::StopProcesses);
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
        Event::Selected {
            entry_index: 0,
            entry_id: "entry-0".into(),
            preview: "an earlier message".into(),
            has_file_changes: false,
        },
    );
    assert_eq!(app.rewind.step, Step::StopProcesses);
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
    assert_eq!(app.rewind.step, Step::StopProcesses);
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
    assert_eq!(app.rewind.step, Step::StopProcesses);
    assert_eq!(notice_text(&app), None);
}

#[test]
fn a_failed_rewind_unlocks_the_panel() {
    let mut app = App::default();
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    app.rewind.sending = true;
    apply_event(&mut app, Event::Failed("Cannot rewind.".into()));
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

#[test]
fn a_failed_highlight_read_keeps_the_panel_locked() {
    let mut app = App::default();
    selected(&mut app, false);
    app.rewind.step = Step::Persistence;
    app.rewind.sending = true;
    apply_event(&mut app, Event::ReadFailed("read failed".into()));
    assert!(app.rewind.sending);
    assert_eq!(notice_text(&app), Some("read failed"));
}
