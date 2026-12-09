//! Inside tmux without the settings Shift+Enter needs, a startup warning names them until they are set or Ctrl+X then `h` hides it.
#![cfg(unix)]

use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use vibe_rs::app::App;
use vibe_rs::server::{HistoryEntry, MessageContent};
use vibe_rs::{tmux, tmux_hint};

const CTRL_X: KeyEvent = KeyEvent::new(KeyCode::Char('x'), KeyModifiers::CONTROL);
const H: KeyEvent = KeyEvent::new(KeyCode::Char('h'), KeyModifiers::NONE);
const DEFAULTS: &str = "on\trex 0.1.0\toff\ttitle,focus";
const READY: &str = "on\trex 0.1.0\ton\ttitle,extkeys";

/// Point the fake tmux at `answer` and re-read it.
fn set_tmux(dir: &Path, answer: &str) {
    std::fs::write(dir.join("answer"), answer).expect("write tmux answer");
    tmux::refresh();
}

/// Enter a tmux session answering `answer`, with a temporary `VIBE_HOME`.
fn session(answer: &str) -> tempfile::TempDir {
    let dir = tempfile::tempdir().expect("temp dir");
    let script = dir.path().join("tmux");
    let file = dir.path().join("answer");
    std::fs::write(
        &script,
        format!("#!/bin/sh\n/bin/cat '{}'\n", file.display()),
    )
    .expect("write fake tmux");
    std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755))
        .expect("make fake tmux executable");
    // macOS scans a new executable on its first run, which can exceed the probe timeout under load.
    let _ = std::process::Command::new(&script).output();
    std::env::set_var("PATH", dir.path());
    std::env::set_var("TMUX", "/tmp/tmux-test/default,1,0");
    std::env::set_var("TMUX_PANE", "%3");
    std::env::set_var("TERM_PROGRAM", "tmux");
    std::env::remove_var("SSH_CONNECTION");
    std::env::remove_var("SSH_TTY");
    std::env::set_var("VIBE_HOME", dir.path());
    set_tmux(dir.path(), answer);
    dir
}

/// Whether a transcript message carries `lead`.
fn shows(app: &App, lead: &str) -> bool {
    app.view.transcript.lines().any(|entry| match entry.entry {
        HistoryEntry::Message(message) => message
            .content
            .iter()
            .any(|block| matches!(block, MessageContent::Text { text } if text.contains(lead))),
        _ => false,
    })
}

fn shown(app: &App) -> bool {
    shows(app, "Shift+Enter sends the prompt in tmux")
}

fn ctrl_x_h(app: &mut App) -> bool {
    assert!(
        !tmux_hint::handle_key(app, &CTRL_X),
        "Ctrl+X still reaches the rail"
    );
    tmux_hint::handle_key(app, &H)
}

#[test]
fn tmux_defaults_get_the_warning_with_every_missing_line() {
    let _home = session(DEFAULTS);
    let mut app = App::default();

    tmux_hint::show(&mut app);
    tmux_hint::show(&mut app);

    assert!(shown(&app));
    let text = app.tmux_keys_hint.clone().unwrap();
    assert!(text.contains("extended-keys on"), "{text}");
    assert!(text.contains("*:extkeys"), "{text}");
    assert!(!text.contains("extended-keys-format"), "{text}");
}

#[test]
fn a_ready_tmux_or_an_unknown_one_gets_no_warning() {
    for answer in [READY, "on\trex 0.1.0", "on"] {
        let _home = session(answer);
        let mut app = App::default();
        tmux_hint::show(&mut app);
        assert!(!shown(&app), "{answer}");
    }
}

#[test]
fn fixing_the_config_drops_the_warning_without_dismissing_it() {
    let home = session(DEFAULTS);
    let mut app = App::default();
    tmux_hint::show(&mut app);

    tmux_hint::refresh(&mut app);
    assert!(shown(&app));
    set_tmux(home.path(), READY);
    tmux_hint::refresh(&mut app);
    assert!(!shown(&app));
    assert_eq!(app.tmux_keys_hint, None);

    set_tmux(home.path(), DEFAULTS);
    let mut next = App::default();
    tmux_hint::show(&mut next);
    assert!(shown(&next));
}

#[test]
fn a_partial_fix_names_the_lines_still_missing() {
    let home = session(DEFAULTS);
    let mut app = App::default();
    tmux_hint::show(&mut app);

    set_tmux(home.path(), "on\trex 0.1.0\ton\ttitle,focus");
    tmux_hint::refresh(&mut app);

    assert!(shown(&app));
    let text = app.tmux_keys_hint.clone().unwrap();
    assert!(text.contains("extkeys'"), "{text}");
    assert!(!text.contains("extended-keys on"), "{text}");
}

#[test]
fn an_unreadable_probe_keeps_the_warning() {
    let home = session(DEFAULTS);
    let mut app = App::default();
    tmux_hint::show(&mut app);

    set_tmux(home.path(), "on");
    tmux_hint::refresh(&mut app);

    assert!(shown(&app));
}

#[test]
fn ctrl_x_then_h_hides_every_tmux_warning_for_later_sessions() {
    let mouse_off = DEFAULTS.replacen("on", "off", 1);
    let _home = session(&mouse_off);
    let mut app = App::default();
    tmux_hint::show(&mut app);
    assert!(shown(&app));
    assert!(shows(&app, "The mouse wheel scrolls the terminal"));

    assert!(ctrl_x_h(&mut app));
    assert!(!shown(&app));
    assert!(!shows(&app, "The mouse wheel scrolls the terminal"));
    assert!(!ctrl_x_h(&mut app));

    let mut next = App::default();
    tmux_hint::show(&mut next);
    assert!(!shown(&next));
    assert!(!shows(&next, "The mouse wheel scrolls the terminal"));
}

fn links(app: &App) -> bool {
    shows(app, "tmux hides link URLs")
}

/// A startup where the terminal, not Vibe, handles clicks.
fn without_capture() -> App {
    let mut app = App::default();
    app.session.startup_config.enable_mouse_capture = false;
    app
}

#[test]
fn the_links_warning_shows_at_one_startup_and_ctrl_x_then_h_hides_it() {
    let _home = session(&format!("{READY}\t3.5a"));
    let mut app = without_capture();
    tmux_hint::show(&mut app);
    tmux_hint::show(&mut app);
    assert!(links(&app));
    assert!(!shown(&app), "Shift+Enter is set up");

    assert!(ctrl_x_h(&mut app));
    assert!(!links(&app));

    let mut next = without_capture();
    tmux_hint::show(&mut next);
    assert!(!links(&next), "shown once");
}

#[test]
fn the_links_warning_waits_while_vibe_opens_links_or_the_box_closes_unread() {
    let _home = session(&format!("{READY}\t3.5a"));
    let mut captured = App::default();
    captured.session.startup_config.enable_mouse_capture = true;
    let mut prompted = without_capture();
    prompted.session.initial_prompt = Some("hi".to_owned());
    let mut picker = without_capture();
    picker.session.startup_resume = vibe_rs::cli::StartupResume::Picker;
    for mut app in [captured, prompted, picker] {
        tmux_hint::show(&mut app);
        assert!(!links(&app));
    }

    let mut next = without_capture();
    tmux_hint::show(&mut next);
    assert!(links(&next), "still shown once");
}
