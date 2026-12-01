//! Onboarding text selection excludes structural characters and shows the clipboard copy notice.

use crossterm::event::{MouseButton, MouseEventKind};
use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::Terminal;

use vibe_rs::app::App;
use vibe_rs::mouse::MouseTarget;
use vibe_rs::pointer::{shape, Shape};
use vibe_rs::setup::wizard::mouse::handle_mouse;
use vibe_rs::setup::wizard::paint;
use vibe_rs::setup::wizard::{OnboardingState, Screen};

use crate::support::mouse;

const AREA: Rect = Rect::new(0, 0, 120, 40);

fn make_wizard(screen: Screen) -> OnboardingState {
    OnboardingState {
        open: true,
        screen,
        ..OnboardingState::default()
    }
}

fn draw_screen(app: &mut App, wizard: &mut OnboardingState) -> Terminal<TestBackend> {
    let mut terminal = Terminal::new(TestBackend::new(AREA.width, AREA.height)).expect("terminal");
    terminal
        .draw(|frame| {
            app.view.mouse_regions.clear();
            vibe_rs::mouse::register_region(app, AREA, MouseTarget::Onboarding);
            paint::draw(app, wizard, frame, AREA);
        })
        .expect("draw");
    terminal
}

fn drag_full_screen(
    app: &mut App,
    wizard: &mut OnboardingState,
) -> (String, Terminal<TestBackend>) {
    let (end_x, end_y) = (AREA.width - 1, AREA.height - 1);
    draw_screen(app, wizard);
    for (kind, col, row) in [
        (MouseEventKind::Down(MouseButton::Left), 0, 0),
        (MouseEventKind::Drag(MouseButton::Left), end_x, end_y),
        (MouseEventKind::Up(MouseButton::Left), end_x, end_y),
    ] {
        handle_mouse(app, wizard, mouse(kind, col, row), MouseTarget::Onboarding);
    }
    let _ = draw_screen(app, wizard);
    let copied = app
        .selection
        .region
        .as_ref()
        .map(|sel| sel.text.clone())
        .unwrap_or_default();
    let terminal = draw_screen(app, wizard);
    (copied, terminal)
}

fn screen_text(terminal: &Terminal<TestBackend>) -> String {
    let buf = terminal.backend().buffer();
    (0..AREA.height)
        .map(|row| {
            (0..AREA.width)
                .map(|col| buf.cell((col, row)).map_or("", |cell| cell.symbol()))
                .collect::<String>()
        })
        .collect::<Vec<_>>()
        .join("\n")
}

fn contains_structural(text: &str) -> bool {
    text.chars().any(|ch| {
        matches!(
            ch,
            '\u{2500}'..='\u{257F}'
                | '\u{2580}'..='\u{259F}'
                | '\u{2800}'..='\u{28FF}'
                | '\u{1FB82}'..='\u{1FB86}'
        )
    })
}

#[test]
fn welcome_selection_copies_text_without_borders_and_shows_notice() {
    let mut app = App::default();
    let mut wizard = make_wizard(Screen::Welcome);
    wizard.welcome_char_index = vibe_rs::setup::wizard::WELCOME_TEXT.len();
    wizard.welcome_done = true;
    let (copied, terminal) = drag_full_screen(&mut app, &mut wizard);
    assert!(
        copied.contains(vibe_rs::setup::wizard::WELCOME_TEXT),
        "{copied}"
    );
    assert!(copied.contains("Enter continue"), "{copied}");
    assert!(
        !contains_structural(&copied),
        "structural chars leaked: {copied}"
    );
    assert!(
        screen_text(&terminal).contains("Copied"),
        "copy notice missing"
    );
    // Wheel scrolling over onboarding does not scroll and must not drop the active selection.
    vibe_rs::mouse::route(&mut app, mouse(MouseEventKind::ScrollDown, 60, 18));
    assert!(
        app.selection.region.is_some(),
        "wheel cleared onboarding selection"
    );
    // Re-dragging while the notice is visible never captures the notice text itself.
    let (copied_again, _) = drag_full_screen(&mut app, &mut wizard);
    assert!(
        !copied_again.contains("Copied"),
        "notice leaked: {copied_again}"
    );
}

#[test]
fn auth_method_selection_excludes_borders_cat_and_arrow_marker() {
    let mut app = App::default();
    let mut wizard = make_wizard(Screen::AuthMethod);
    let (copied, terminal) = drag_full_screen(&mut app, &mut wizard);
    assert!(copied.contains("Welcome to Mistral Vibe"), "{copied}");
    assert!(copied.contains("Launch browser"), "{copied}");
    assert!(copied.contains("Use an API key"), "{copied}");
    assert!(copied.contains("Recommended"), "{copied}");
    assert!(
        !contains_structural(&copied),
        "structural chars leaked: {copied}"
    );
    assert!(
        !copied.lines().any(|line| line.trim() == ">"),
        "marker leaked: {copied}"
    );
    assert!(
        screen_text(&terminal).contains("Copied"),
        "copy notice missing"
    );
}

#[test]
fn theme_selection_preview_excludes_box_table_and_quote_bars() {
    let mut app = App::default();
    let mut wizard = make_wizard(Screen::ThemeSelection);
    let (code_copied, _) = drag_full_screen(&mut app, &mut wizard);
    assert!(
        code_copied
            .contains("def greet(name: str = \"World\") -> str:\n    return f\"Hello, {name}!\""),
        "code indentation lost: {code_copied:?}"
    );
    wizard.preview_scroll = 10;
    let (copied, terminal) = drag_full_screen(&mut app, &mut wizard);
    assert!(copied.contains("Select your preferred theme"), "{copied}");
    assert!(copied.contains("Blockquote"), "{copied}");
    assert!(
        copied.contains("Column 1  Column 2"),
        "table cells should join: {copied}"
    );
    assert!(
        copied.contains("Item 1  Item 2"),
        "table cells should join: {copied}"
    );
    assert!(
        !contains_structural(&copied),
        "structural chars leaked: {copied}"
    );
    assert!(
        screen_text(&terminal).contains("Copied"),
        "copy notice missing"
    );
    // Clicking a theme row clears any active selection and updates the theme.
    let (rect, index) = wizard.theme_rows[1];
    handle_mouse(
        &mut app,
        &mut wizard,
        mouse(MouseEventKind::Down(MouseButton::Left), rect.x + 2, rect.y),
        MouseTarget::OnboardingThemeList,
    );
    handle_mouse(
        &mut app,
        &mut wizard,
        mouse(MouseEventKind::Up(MouseButton::Left), rect.x + 2, rect.y),
        MouseTarget::OnboardingThemeList,
    );
    assert_eq!(wizard.theme_index, index);
    assert!(app.selection.region.is_none());
}

#[test]
fn api_key_and_browser_sign_in_selection_copies_urls_and_steps_cleanly() {
    let mut app = App::default();
    let mut wizard = make_wizard(Screen::ApiKey);
    let (copied, _) = drag_full_screen(&mut app, &mut wizard);
    assert!(copied.contains("Paste API key"), "{copied}");
    assert!(
        copied.contains("https://github.com/mistralai/mistral-vibe"),
        "{copied}"
    );
    assert!(
        !contains_structural(&copied),
        "structural chars leaked: {copied}"
    );

    let mut app = App::default();
    let mut wizard = make_wizard(Screen::BrowserSignIn);
    wizard.browser_sign_in.sign_in_url = Some("https://console.mistral.ai/auth?id=123".into());
    wizard.browser_sign_in.show_url_help = true;
    wizard.browser_sign_in.reveal_sign_in_url = true;
    let (copied, _) = drag_full_screen(&mut app, &mut wizard);
    assert!(copied.contains("Open browser"), "{copied}");
    assert!(
        copied.contains("https://console.mistral.ai/auth?id=123"),
        "{copied}"
    );
    assert!(
        !contains_structural(&copied),
        "structural chars leaked: {copied}"
    );
    assert!(
        !copied.lines().any(|line| line.trim() == ">"),
        "marker leaked: {copied}"
    );
}

#[test]
fn api_key_docs_link_hover_covers_full_painted_url() {
    let mut app = App::default();
    let mut wizard = make_wizard(Screen::ApiKey);
    draw_screen(&mut app, &mut wizard);
    let docs = app
        .view
        .link_hitmap
        .iter()
        .find(|link| link.target().contains("readme-ov-file#configuration"))
        .expect("docs link registered");
    let url = "https://github.com/mistralai/mistral-vibe?tab=readme-ov-file#configuration";
    let start_x = 27u16;
    let end_x = start_x + url.len() as u16 - 1;
    assert!(
        (0..AREA.height).any(|y| docs.contains((start_x, y)) && docs.contains((end_x, y))),
        "docs link hitmap must span the entire painted URL"
    );
}

#[test]
fn pointer_shape_is_text_over_onboarding_copy_and_default_over_chrome() {
    let mut app = App::default();
    let mut wizard = make_wizard(Screen::Welcome);
    wizard.welcome_char_index = vibe_rs::setup::wizard::WELCOME_TEXT.len();
    wizard.welcome_done = true;
    draw_screen(&mut app, &mut wizard);
    // Margin cell (0, 0) is chrome; the welcome text center (60, 18) is selectable.
    app.view.mouse_position = Some((0, 0));
    assert_eq!(shape(&app), Shape::Default);
    app.view.mouse_position = Some((60, 18));
    assert_eq!(shape(&app), Shape::Text);
}

#[test]
fn custom_domain_selection_rejoins_wrapped_feedback_and_excludes_borders() {
    let mut app = App::default();
    let mut wizard = make_wizard(Screen::CustomDomain);
    wizard.custom_domain.value = "console.example.com".into();
    wizard.custom_domain.validation = vibe_rs::setup::wizard::ValidationState::Warning(
        "Mistral private-cloud domain detected. For Mistral-hosted accounts, use console.mistral.ai. Proceed only for self-hosted deployments.".into(),
    );
    let (copied, _) = drag_full_screen(&mut app, &mut wizard);
    assert!(copied.contains("console.example.com"), "{copied}");
    assert!(
        copied.contains("For Mistral-hosted accounts, use console.mistral.ai."),
        "{copied}"
    );
    assert!(
        !copied.starts_with('\n'),
        "no leading blank lines: {copied:?}"
    );
    assert!(
        !contains_structural(&copied),
        "structural chars leaked: {copied}"
    );
}
