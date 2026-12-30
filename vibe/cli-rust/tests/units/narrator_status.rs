//! The narrator status row reserves its content width in each state.

use vibe_rs::app::{App, Status};
use vibe_rs::completion_manager::CompletionEntry;
use vibe_rs::turn_summary::NarratorState;
use vibe_rs::ui::narrator::width;

#[test]
fn row_width_follows_the_narrator_state() {
    let mut app = App::default();
    assert_eq!(width(&app), 0);
    app.narrator.state = NarratorState::Summarizing;
    assert_eq!(
        width(&app),
        "█ summarizing Esc/Ctrl+C to stop".chars().count() as u16
    );
    app.narrator.state = NarratorState::Speaking;
    for frame in 0..6 {
        app.narrator.frame = frame;
        assert_eq!(
            width(&app),
            "▂▅▇ speaking Esc/Ctrl+C to stop".chars().count() as u16
        );
    }
    app.chat_input.input = "draft".into();
    assert_eq!(
        width(&app),
        "▂▅▇ speaking Esc to stop".chars().count() as u16,
        "Ctrl+C clears the typed prompt first"
    );
    app.completion.entries = vec![CompletionEntry {
        label: "/theme".to_owned(),
        description: String::new(),
        origin: None,
    }];
    assert_eq!(
        width(&app),
        "▂▅▇ speaking ".chars().count() as u16,
        "Esc closes the popup first"
    );
    app.completion.entries.clear();
    app.chat_input.input.clear();
    app.vim.enabled = true;
    assert_eq!(
        width(&app),
        "▂▅▇ speaking Ctrl+C to stop".chars().count() as u16,
        "vim Insert mode takes Esc"
    );
    app.vim.enabled = false;
    app.code_preview.area = ratatui::layout::Rect::new(0, 0, 10, 4);
    assert_eq!(
        width(&app),
        "▂▅▇ speaking Ctrl+C to stop".chars().count() as u16,
        "an open code preview takes Esc"
    );
    app.code_preview.area = ratatui::layout::Rect::default();
    app.theme_picker.open = true;
    assert_eq!(
        width(&app),
        "▂▅▇ speaking Ctrl+C to stop".chars().count() as u16,
        "a picker takes Esc, Ctrl+C still stops"
    );
    app.theme_picker.open = false;
    app.session
        .shell_operations
        .push(vibe_rs::commands::shell::ShellOperation::new("op"));
    assert_eq!(
        width(&app),
        "▂▅▇ speaking Ctrl+C to stop".chars().count() as u16,
        "Esc interrupts the shell command first"
    );
    app.session.shell_operations.clear();
    app.session.status = Status::Generating {
        since: vibe_rs::clock::now(),
    };
    assert_eq!(
        width(&app),
        "▂▅▇ speaking Ctrl+C to stop".chars().count() as u16,
        "Esc interrupts the turn first"
    );
    app.session.status = Status::default();
    app.approval.open = true;
    assert_eq!(
        width(&app),
        "▂▅▇ speaking ".chars().count() as u16,
        "both keys deny the approval first"
    );
    app.approval.open = false;
    app.sessions_page.open = true;
    assert_eq!(
        width(&app),
        "▂▅▇ speaking ".chars().count() as u16,
        "Ctrl+C closes the sessions page first"
    );
    app.sessions_page.open = false;
    app.loops.open = true;
    assert_eq!(
        width(&app),
        "▂▅▇ speaking ".chars().count() as u16,
        "Ctrl+C closes the loops panel first"
    );
    app.loops.open = false;
    app.subagents.viewed_subagent_id = Some("child".into());
    assert_eq!(
        width(&app),
        "▂▅▇ speaking ".chars().count() as u16,
        "a subagent view takes both keys"
    );
}

#[test]
fn a_picker_over_a_set_aside_question_hides_the_ctrl_c_stop() {
    let mut app = App::default();
    app.narrator.state = NarratorState::Speaking;
    app.question_app.open = true;
    app.rail.above_answer = true;
    app.theme_picker.open = true;

    assert_eq!(
        width(&app),
        "▂▅▇ speaking ".chars().count() as u16,
        "Ctrl+C closes the picker first"
    );
}
