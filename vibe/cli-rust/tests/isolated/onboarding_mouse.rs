//! Onboarding mouse interactions: click-to-select theme rows, link hit-testing.

use std::sync::Arc;

use crossterm::event::{KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::Terminal;
use vibe_rs::app::App;
use vibe_rs::mouse::MouseTarget;
use vibe_rs::setup::wizard::mouse::handle_mouse;
use vibe_rs::setup::wizard::{paint, InputCard, OnboardingInput, OnboardingState, Screen};

fn down(col: u16, row: u16) -> MouseEvent {
    MouseEvent {
        kind: MouseEventKind::Down(MouseButton::Left),
        column: col,
        row,
        modifiers: KeyModifiers::NONE,
    }
}

fn up(col: u16, row: u16) -> MouseEvent {
    MouseEvent {
        kind: MouseEventKind::Up(MouseButton::Left),
        column: col,
        row,
        modifiers: KeyModifiers::NONE,
    }
}

fn drag(col: u16, row: u16) -> MouseEvent {
    MouseEvent {
        kind: MouseEventKind::Drag(MouseButton::Left),
        column: col,
        row,
        modifiers: KeyModifiers::NONE,
    }
}

#[test]
fn clicking_a_theme_row_selects_that_theme() {
    let mut app = App::default();
    let mut wizard = OnboardingState {
        theme_rows: vec![(Rect::new(45, 4, 30, 1), 2), (Rect::new(45, 8, 30, 1), 7)],
        ..OnboardingState::default()
    };
    handle_mouse(
        &mut app,
        &mut wizard,
        down(60, 8),
        MouseTarget::OnboardingThemeList,
    );
    handle_mouse(
        &mut app,
        &mut wizard,
        up(60, 8),
        MouseTarget::OnboardingThemeList,
    );
    assert_eq!(wizard.theme_index, 7);
}

#[test]
fn clicking_a_theme_row_clears_the_text_selection() {
    vibe_rs::clipboard::set_sink(Arc::new(vibe_rs::clipboard::NullClipboard));
    let area = Rect::new(0, 0, 120, 40);
    let mut app = App::default();
    let mut wizard = OnboardingState {
        open: true,
        screen: Screen::ThemeSelection,
        ..OnboardingState::default()
    };
    let mut terminal = Terminal::new(TestBackend::new(area.width, area.height)).unwrap();
    let mut draw = |app: &mut App, wizard: &mut OnboardingState| {
        terminal
            .draw(|frame| {
                app.view.mouse_regions.clear();
                vibe_rs::mouse::register_region(app, area, MouseTarget::Onboarding);
                paint::draw(app, wizard, frame, area);
            })
            .unwrap();
    };
    draw(&mut app, &mut wizard);
    for event in [down(0, 0), drag(119, 39), up(119, 39)] {
        handle_mouse(&mut app, &mut wizard, event, MouseTarget::Onboarding);
    }
    draw(&mut app, &mut wizard);
    assert!(app.selection.region.is_some());

    let (rect, index) = wizard.theme_rows[1];
    handle_mouse(
        &mut app,
        &mut wizard,
        down(rect.x + 2, rect.y),
        MouseTarget::OnboardingThemeList,
    );
    handle_mouse(
        &mut app,
        &mut wizard,
        up(rect.x + 2, rect.y),
        MouseTarget::OnboardingThemeList,
    );
    assert_eq!(wizard.theme_index, index);
    assert!(app.selection.region.is_none());
}

#[test]
fn clicking_between_theme_rows_selects_nothing() {
    let mut app = App::default();
    let mut wizard = OnboardingState {
        theme_rows: vec![(Rect::new(45, 4, 30, 1), 2)],
        ..OnboardingState::default()
    };
    let before = wizard.theme_index;
    handle_mouse(
        &mut app,
        &mut wizard,
        down(60, 6),
        MouseTarget::OnboardingThemeList,
    );
    handle_mouse(
        &mut app,
        &mut wizard,
        up(60, 6),
        MouseTarget::OnboardingThemeList,
    );
    assert_eq!(wizard.theme_index, before);
}

#[test]
fn clicking_an_input_card_focuses_it_and_places_the_caret() {
    let mut app = App::default();
    let mut wizard = OnboardingState {
        screen: Screen::CustomDomain,
        custom_domain: OnboardingInput {
            value: "my.example".into(),
            ..OnboardingInput::default()
        },
        custom_domain_api: OnboardingInput {
            value: "https://api.my.example".into(),
            cursor: 22,
            ..OnboardingInput::default()
        },
        custom_domain_focus: 1,
        custom_domain_feedback: 1,
        input_rows: vec![
            (Rect::new(22, 20, 76, 3), InputCard::Domain),
            (Rect::new(22, 24, 76, 3), InputCard::DomainApi),
        ],
        ..OnboardingState::default()
    };
    // Click inside the domain card's value row, 3 columns in.
    handle_mouse(
        &mut app,
        &mut wizard,
        down(25, 21),
        MouseTarget::OnboardingInputs,
    );
    assert_eq!(wizard.custom_domain_focus, 0);
    assert_eq!(wizard.custom_domain.cursor, 0);
    // The feedback row is change-driven: focus never repaints it.
    assert_eq!(wizard.custom_domain_feedback, 1);

    // Clicking past the value clamps the caret to the end.
    handle_mouse(
        &mut app,
        &mut wizard,
        down(90, 25),
        MouseTarget::OnboardingInputs,
    );
    assert_eq!(wizard.custom_domain_focus, 1);
    assert_eq!(wizard.custom_domain_api.cursor, 22);
}

#[test]
fn clicking_the_api_key_card_moves_its_caret() {
    let mut app = App::default();
    let mut wizard = OnboardingState {
        screen: Screen::ApiKey,
        api_key_input: OnboardingInput {
            value: "test-key".into(),
            cursor: 8,
            ..OnboardingInput::default()
        },
        input_rows: vec![(Rect::new(22, 20, 76, 3), InputCard::ApiKey)],
        ..OnboardingState::default()
    };
    handle_mouse(
        &mut app,
        &mut wizard,
        down(29, 21),
        MouseTarget::OnboardingInputs,
    );
    assert_eq!(wizard.api_key_input.cursor, 4);
}
