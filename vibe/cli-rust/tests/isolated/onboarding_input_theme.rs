//! The wizard renders on the theme background: every screen cell is filled
//! with `$background` and the inputs render on it, so `Clear`-ed
//! areas (input cards, the welcome box) must repaint the theme background
//! instead of leaving the terminal default.

use std::sync::Arc;

use crossterm::event::{KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::style::Color;
use ratatui::Terminal;
use vibe_rs::app::App;
use vibe_rs::mouse::MouseTarget;
use vibe_rs::setup::wizard::{mouse::handle_mouse, paint, OnboardingState, Screen};
use vibe_rs::ui::theme;

fn assert_no_terminal_default_background(screen: Screen) {
    let mut app = App::default();
    let mut wizard = OnboardingState {
        screen,
        ..OnboardingState::default()
    };
    let mut terminal = Terminal::new(TestBackend::new(120, 40)).unwrap();
    terminal
        .draw(|f| paint::draw(&mut app, &mut wizard, f, f.area()))
        .unwrap();
    for cell in terminal.backend().buffer().content() {
        assert_ne!(
            cell.bg,
            Color::Reset,
            "a wizard cell was left on the terminal-default background"
        );
    }
}

#[test]
fn welcome_and_input_screens_paint_the_theme_background() {
    theme::set_active("atom-one-dark");
    // The invariant only bites on truecolor themes; ANSI themes use Reset.
    assert_ne!(theme::background(), Color::Reset);
    for screen in [Screen::Welcome, Screen::CustomDomain, Screen::ApiKey] {
        assert_no_terminal_default_background(screen);
    }
}

#[test]
fn theme_preview_selection_preserves_code_indent_on_truecolor_and_ansi() {
    vibe_rs::clipboard::set_sink(Arc::new(vibe_rs::clipboard::NullClipboard));
    let area = Rect::new(0, 0, 120, 40);
    let ev = |kind, column, row| MouseEvent {
        kind,
        column,
        row,
        modifiers: KeyModifiers::NONE,
    };
    for name in ["tokyo-night", "ansi-dark"] {
        theme::set_active(name);
        let mut app = App::default();
        let mut wizard = OnboardingState {
            open: true,
            screen: Screen::ThemeSelection,
            ..OnboardingState::default()
        };
        let mut terminal = Terminal::new(TestBackend::new(area.width, area.height)).unwrap();
        let draw =
            |app: &mut App, wizard: &mut OnboardingState, term: &mut Terminal<TestBackend>| {
                term.draw(|f| {
                    app.view.mouse_regions.clear();
                    vibe_rs::mouse::register_region(app, area, MouseTarget::Onboarding);
                    paint::draw(app, wizard, f, area);
                })
                .unwrap();
            };
        draw(&mut app, &mut wizard, &mut terminal);
        handle_mouse(
            &mut app,
            &mut wizard,
            ev(MouseEventKind::Down(MouseButton::Left), 0, 0),
            MouseTarget::Onboarding,
        );
        handle_mouse(
            &mut app,
            &mut wizard,
            ev(MouseEventKind::Drag(MouseButton::Left), 119, 39),
            MouseTarget::Onboarding,
        );
        handle_mouse(
            &mut app,
            &mut wizard,
            ev(MouseEventKind::Up(MouseButton::Left), 119, 39),
            MouseTarget::Onboarding,
        );
        draw(&mut app, &mut wizard, &mut terminal);
        let copied = app
            .selection
            .region
            .as_ref()
            .map(|sel| sel.text.as_str())
            .unwrap_or("");
        assert!(
            copied.contains(
                "def greet(name: str = \"World\") -> str:\n    return f\"Hello, {name}!\""
            ),
            "{name} lost code indentation: {copied:?}"
        );
    }
}
