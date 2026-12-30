use serde_json::json;

use super::{
    push, queue, running, CANCEL_LAST_QUEUED, CANCEL_WAITING_COMMAND, RUN_WAITING_COMMAND,
};
use crate::app::{App, Status};
use crate::message_queue::{Prompt, QueueItem};

fn busy_app(status: Status) -> App {
    let mut app = App::default();
    app.session.session_id = Some("sess".into());
    app.session.active_turn_id = Some("turn".into());
    app.session.status = status;
    app.queue.items = vec![QueueItem {
        queue_item_id: Some("q-a".into()),
        message_id: "a".into(),
        server_message_id: "a".into(),
        prompt: Prompt::from("a".to_owned()),
        mentions: None,
        sent: true,
        ever_sent: true,
        revision: 0,
        replacing: false,
        behind_compact: false,
    }];
    app.view.transcript.add(&json!({
        "entry": {
            "id": "a",
            "type": "message",
            "role": "user",
            "content": [{"type": "text", "text": "a"}],
            "generationStatus": "completed",
            "local": true,
            "pending": true
        }
    }));
    app
}

#[test]
fn a_command_waiting_for_the_turn_takes_esc_and_offers_tab() {
    let mut app = busy_app(Status::Generating {
        since: crate::clock::now(),
    });
    app.waiting
        .push_back(crate::commands::waiting::Waiting::Command("/config".into()));
    assert!(
        running(&app).is_empty(),
        "Esc cancels the command and Ctrl+C the queued prompt"
    );
    assert_eq!(
        queue(&app),
        [
            CANCEL_WAITING_COMMAND,
            RUN_WAITING_COMMAND,
            ("Enter", "steer"),
            CANCEL_LAST_QUEUED
        ]
    );

    app.queue.items.clear();
    assert_eq!(running(&app), [("Ctrl+C", "interrupt")]);
}

#[test]
fn composer_queue_hints_need_the_composer_to_own_the_keys() {
    let mut app = busy_app(Status::Generating {
        since: crate::clock::now(),
    });
    assert_eq!(running(&app), [("Esc", "interrupt")]);
    assert_eq!(queue(&app), [("Enter", "steer"), CANCEL_LAST_QUEUED]);

    app.rail.focused = true;
    assert!(
        running(&app).is_empty(),
        "Ctrl+C cancels a queued prompt first"
    );
    assert_eq!(
        queue(&app),
        [CANCEL_LAST_QUEUED],
        "the rail takes Esc and Enter; Ctrl+C still cancels"
    );
    app.queue.items.clear();
    assert_eq!(running(&app), [("Ctrl+C", "interrupt")]);
    assert!(queue(&app).is_empty());

    app.subagents.list.focused = true;
    assert!(
        running(&app).is_empty(),
        "Ctrl+C closes the open list first"
    );
}

#[test]
fn the_focused_list_advertises_only_the_ctrl_c_step_that_runs() {
    let mut app = busy_app(Status::Generating {
        since: crate::clock::now(),
    });
    app.subagents.list.focused = true;
    app.chat_input.input = "draft".into();
    assert!(running(&app).is_empty(), "Ctrl+C first clears the prompt");

    app.chat_input.input.clear();
    app.subagents.viewed_subagent_id = Some("child".into());
    assert!(
        running(&app).is_empty(),
        "in a child view Ctrl+C only warns"
    );

    app.subagents.viewed_subagent_id = None;
    app.approval.open = true;
    assert!(
        running(&app).is_empty(),
        "an approval over the list takes both keys"
    );
}

#[test]
fn a_picker_approval_or_question_opened_during_a_turn_hides_the_interrupt_hints() {
    let mut app = busy_app(Status::Generating {
        since: crate::clock::now(),
    });
    app.queue.items.clear();
    app.question_app.open = true;
    assert!(running(&app).is_empty(), "both keys cancel the question");
    app.question_app.open = false;
    app.theme_picker.open = true;
    assert!(running(&app).is_empty());

    app.approval.open = true;
    assert!(running(&app).is_empty(), "both keys deny the approval");
    app.approval.open = false;
    app.theme_picker.open = false;
    assert_eq!(running(&app), [("Esc/Ctrl+C", "interrupt")]);
    app.code_preview.area = ratatui::layout::Rect::new(0, 0, 10, 4);
    assert_eq!(
        running(&app),
        [("Ctrl+C", "interrupt")],
        "Esc only closes an open code preview"
    );
}

#[test]
fn the_rail_over_a_question_advertises_no_ctrl_c_step() {
    let mut app = busy_app(Status::Generating {
        since: crate::clock::now(),
    });
    app.question_app.open = true;
    app.rail.focused = true;
    app.rail.above_answer = true;

    assert!(
        running(&app).is_empty(),
        "Ctrl+C comes back to the question"
    );
    assert!(queue(&app).is_empty(), "Ctrl+C keeps the queue");
}

#[test]
fn vim_insert_mode_takes_esc_so_only_ctrl_c_interrupts() {
    let mut app = busy_app(Status::Generating {
        since: crate::clock::now(),
    });
    app.vim.enabled = true;
    assert!(running(&app).is_empty());
    assert_eq!(queue(&app), [("Enter", "steer"), CANCEL_LAST_QUEUED]);
    app.queue.items.clear();
    assert_eq!(running(&app), [("Ctrl+C", "interrupt")]);
    app.vim.mode = crate::vim::Mode::Normal;
    assert_eq!(running(&app), [("Esc/Ctrl+C", "interrupt")]);
}

#[test]
fn a_typed_prompt_takes_ctrl_c_so_only_esc_interrupts() {
    let mut app = busy_app(Status::Generating {
        since: crate::clock::now(),
    });
    app.queue.items.clear();
    app.chat_input.input = "draft".into();
    assert_eq!(running(&app), [("Esc", "interrupt")]);
    app.completion.entries = vec![crate::completion_manager::CompletionEntry {
        label: "/theme".to_owned(),
        description: String::new(),
        origin: None,
    }];
    assert!(running(&app).is_empty(), "Esc closes the popup first");
    app.completion.entries.clear();
    app.chat_input.input.clear();
    app.todo_sidebar.open = true;
    app.todo_sidebar.visible = true;
    assert_eq!(
        running(&app),
        [("Ctrl+C", "interrupt")],
        "Esc undocks the plan panel first"
    );
    app.session
        .shell_operations
        .push(crate::commands::shell::ShellOperation::new("op"));
    assert_eq!(
        running(&app),
        [("Ctrl+C", "interrupt")],
        "a shell command beside a turn leaves Esc to the panel and the turn"
    );
    let turn = std::mem::replace(&mut app.session.status, Status::Ready);
    assert_eq!(
        running(&app),
        [("Esc/Ctrl+C", "interrupt")],
        "a shell command takes Esc before the panel"
    );
    app.session.status = turn;
    app.session.shell_operations.clear();
    app.todo_sidebar.open = false;
    app.voice.transcribe_state = crate::voice::TranscribeState::Recording;
    assert!(running(&app).is_empty(), "recording takes both keys");
    app.voice.transcribe_state = crate::voice::TranscribeState::Idle;
    crate::reverse_search::open(&mut app);
    assert!(running(&app).is_empty(), "reverse search takes both keys");
    app.reverse_search = None;
    app.queue.selected = Some("a".into());
    assert!(running(&app).is_empty(), "queue selection takes both keys");
    app.queue.editing = true;
    assert_eq!(
        running(&app),
        [("Ctrl+C", "interrupt")],
        "an edit takes only Esc"
    );
    app.queue.editing = false;
    app.approval.open = true;
    assert!(
        running(&app).is_empty(),
        "the approval over the selection takes both keys"
    );
    app.approval.open = false;
    app.queue.selected = None;
    app.narrator.state = crate::turn_summary::NarratorState::Speaking;
    assert_eq!(
        running(&app),
        [("Esc", "interrupt")],
        "Ctrl+C stops the narrator first"
    );
    app.narrator.state = crate::turn_summary::NarratorState::Idle;
    app.chat_input.input = "draft".into();
    app.vim.enabled = true;
    assert!(running(&app).is_empty(), "vim Insert mode takes Esc");
    app.chat_input.input.clear();
    assert_eq!(running(&app), [("Ctrl+C", "interrupt")]);
}

#[test]
fn the_queue_header_offers_ctrl_c_only_when_it_reaches_the_queue() {
    let mut app = busy_app(Status::Generating {
        since: crate::clock::now(),
    });
    app.narrator.state = crate::turn_summary::NarratorState::Speaking;
    assert_eq!(
        queue(&app),
        [("Enter", "steer")],
        "the narrator stops first"
    );
    app.narrator.state = crate::turn_summary::NarratorState::Idle;
    app.voice.transcribe_state = crate::voice::TranscribeState::Recording;
    assert!(
        !queue(&app).contains(&CANCEL_LAST_QUEUED),
        "recording takes Ctrl+C"
    );
}

#[test]
fn startup_cancellation_needs_the_composer_to_own_the_keys() {
    let mut app = busy_app(Status::Starting);
    assert_eq!(queue(&app), [CANCEL_LAST_QUEUED]);

    app.model_picker.open = true;
    assert!(queue(&app).is_empty(), "the picker owns the keys");
}

#[test]
fn the_elapsed_time_stays_when_no_hint_applies() {
    let text = |prefix: &str, hints: &[crate::hints::Hint]| {
        let mut spans = Vec::new();
        push(&mut spans, prefix.to_owned(), hints);
        spans
            .iter()
            .map(|span| span.content.as_ref())
            .collect::<String>()
    };

    assert_eq!(text("12s ", &[]), "(12s)");
    assert_eq!(text("", &[]), "");
    assert_eq!(
        text("12s ", &[("Esc", "interrupt")]),
        "(12s Esc to interrupt)"
    );
}

#[test]
fn a_child_view_offers_ctrl_c_alone_while_the_viewed_subagent_can_be_stopped() {
    let mut app = App::default();
    app.subagents
        .replace_child_session(crate::server::PublicChildSession {
            id: "child".into(),
            status: crate::server::SessionStatus::Running,
            active_turn_id: Some("turn".into()),
            ..Default::default()
        });
    crate::subagents::refresh(&mut app);
    crate::subagents::show_subagent_chat(&mut app, "child");
    assert_eq!(
        running(&app),
        [("Ctrl+C", "interrupt")],
        "Esc only goes back"
    );

    let asked = ("child".to_owned(), "turn".to_owned());
    app.subagents.stop_requested.insert(asked);
    assert!(running(&app).is_empty(), "the stop is already sent");
}
