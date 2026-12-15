//! Left opens the Sessions page only on an empty, reachable composer taking keys.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use vibe_rs::app::{App, Status};
use vibe_rs::event_loop::route_key;
use vibe_rs::sessions_page::{self, actions, left_opens};
use vibe_rs::trust_gate::Outcome;
use vibe_rs::voice::TranscribeState;

use crate::support::stub;

fn left() -> KeyEvent {
    KeyEvent::from(KeyCode::Left)
}

#[test]
fn left_on_an_empty_composer_opens_the_page() {
    assert!(left_opens(&App::default(), &left(), None));
}

#[test]
fn left_with_text_or_modifiers_moves_the_caret() {
    let mut app = App::default();
    app.chat_input.input = "draft".into();
    assert!(!left_opens(&app, &left(), None));
    let shifted = KeyEvent::new(KeyCode::Left, KeyModifiers::SHIFT);
    assert!(!left_opens(&App::default(), &shifted, None));
}

#[test]
fn left_in_a_slash_or_shell_mode_stays_in_the_composer() {
    let mut app = App::default();
    app.chat_input.mode = vibe_rs::input_modes::InputMode::Slash;
    assert!(!left_opens(&app, &left(), None));
}

#[test]
fn left_on_an_empty_composer_works_in_vim_normal_and_insert_unless_an_operator_is_pending() {
    let mut app = App::default();
    app.vim.enabled = true;
    app.vim.mode = vibe_rs::vim::Mode::Normal;
    assert!(left_opens(&app, &left(), None));
    assert!(!left_opens(
        &app,
        &left(),
        Some(vibe_rs::vim::Pending::Operator('d'))
    ));
    app.vim.pending = Some(vibe_rs::vim::Pending::Operator('d'));
    assert!(!left_opens(&app, &left(), None));
    app.vim.pending = None;
    app.vim.mode = vibe_rs::vim::Mode::Insert;
    assert!(left_opens(&app, &left(), None));
}

#[test]
fn route_key_in_vim_normal_mode_blocks_left_after_a_pending_operator_and_opens_otherwise() {
    let client = stub();
    let mut app = App::default();
    app.vim.enabled = true;
    app.vim.mode = vibe_rs::vim::Mode::Normal;

    route_key(&mut app, &client, KeyEvent::from(KeyCode::Char('d')));
    assert_eq!(app.vim.pending, Some(vibe_rs::vim::Pending::Operator('d')));
    route_key(&mut app, &client, left());
    assert!(
        !app.sessions_page.open,
        "pending operator must consume Left"
    );
    assert_eq!(app.vim.pending, None);

    route_key(&mut app, &client, left());
    assert!(
        app.sessions_page.open,
        "plain Left in vim Normal opens Sessions"
    );
}

#[test]
fn left_while_another_surface_failed_recording_or_switching_does_nothing() {
    let mut app = App::default();
    app.sessions_page.open = true;
    assert!(!left_opens(&app, &left(), None));

    let mut failed = App::default();
    failed.session.status = Status::Failed;
    assert!(!left_opens(&failed, &left(), None));

    let mut recording = App::default();
    recording.voice.transcribe_state = TranscribeState::Recording;
    assert!(!left_opens(&recording, &left(), None));

    let mut switching = App::default();
    switching.sessions_page.busy = Some("other".into());
    actions::after_trust_open(&mut switching, &stub(), "other".into(), 0, Outcome::Trusted);
    assert!(sessions_page::switching(&switching));
    assert!(!left_opens(&switching, &left(), None));
}
