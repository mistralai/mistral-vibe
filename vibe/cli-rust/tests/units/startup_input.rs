//! Launch classification and the input a picker-first startup drops.

use std::time::Duration;

use clap::Parser;
use crossterm::event::{Event, KeyCode, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::layout::{Position, Rect};
use ratatui::style::Color;
use vibe_rs::app::{App, Status};
use vibe_rs::cli::{Cli, StartupInput};
use vibe_rs::startup_input::drops;

use crate::support::{ctrl, key, render};

fn input(args: &[&str]) -> StartupInput {
    Cli::parse_from(std::iter::once("vibe-rs").chain(args.iter().copied())).startup_input()
}

#[test]
fn only_a_picker_or_wizard_launch_ignores_startup_input() {
    for args in [&[][..], &["fix it"], &["--continue"], &["--resume", "abc"]] {
        assert_eq!(input(args), StartupInput::Composer, "{args:?}");
    }
    for args in [&["--resume"][..], &["--setup"], &["fix it", "--resume"]] {
        assert_eq!(input(args), StartupInput::Ignored, "{args:?}");
    }
}

fn enter() -> Event {
    Event::Key(key(KeyCode::Enter))
}

fn starting_picker_launch() -> App {
    let mut app = App::default();
    app.session.startup_input = StartupInput::Ignored;
    app
}

fn picker_shown(app: &mut App, ago: Duration) {
    app.sessions_page.open = true;
    app.sessions_page.accepts_at =
        (vibe_rs::clock::now() + Duration::from_secs(1)).checked_sub(ago);
}

#[test]
fn a_composer_launch_drops_nothing() {
    let app = App::default();
    assert!(!drops(&app, &enter()));
}

#[test]
fn keys_pastes_and_clicks_before_the_picker_are_dropped_but_ctrl_c_goes_through() {
    let app = starting_picker_launch();
    assert!(drops(&app, &enter()));
    assert!(drops(&app, &Event::Paste("fix it".into())));
    assert!(!drops(&app, &Event::Key(ctrl('c'))));
    assert!(!drops(&app, &Event::FocusGained));
    let click = |kind| {
        Event::Mouse(MouseEvent {
            kind,
            column: 0,
            row: 0,
            modifiers: KeyModifiers::NONE,
        })
    };
    assert!(drops(&app, &click(MouseEventKind::Down(MouseButton::Left))));
    assert!(!drops(&app, &click(MouseEventKind::ScrollDown)));
}

#[test]
fn the_trust_gate_gets_its_keys() {
    let mut app = starting_picker_launch();
    app.trust.open = true;
    assert!(!drops(&app, &enter()));
}

#[test]
fn keys_within_the_grace_period_are_dropped_then_the_filter_lifts() {
    let mut app = starting_picker_launch();
    picker_shown(&mut app, Duration::ZERO);
    assert!(drops(&app, &enter()));
    picker_shown(&mut app, Duration::from_secs(2));
    assert!(!drops(&app, &enter()));
}

#[test]
fn the_filter_lifts_when_startup_ends_without_a_picker() {
    for status in [Status::Ready, Status::Failed] {
        let mut app = starting_picker_launch();
        app.set_status(status);
        assert!(!drops(&app, &enter()));
    }
}

#[test]
fn closing_the_picker_within_the_grace_period_lifts_the_filter() {
    let mut app = starting_picker_launch();
    picker_shown(&mut app, Duration::ZERO);
    app.sessions_page.open = false;
    assert!(!drops(&app, &enter()));
}

/// The marker's color and the caret cell the composer reports.
fn composer(app: &mut App) -> (Color, Option<Position>) {
    let mut caret = None;
    let buffer = render(40, 4, |frame| {
        caret = vibe_rs::ui::chat_input::draw(app, frame, Rect::new(0, 0, 40, 4));
    });
    (buffer[(0, 1)].fg, caret)
}

#[test]
fn the_composer_shows_a_muted_marker_and_no_caret_while_it_ignores_input() {
    let mut app = starting_picker_launch();
    let (ignoring, caret) = composer(&mut app);
    assert!(caret.is_none(), "no caret invites a dropped key");

    app.set_status(Status::Ready);
    let (ready, caret) = composer(&mut app);
    assert!(caret.is_some(), "the caret is back once input is accepted");
    assert_ne!(ignoring, ready, "the marker leaves its muted color");
}
