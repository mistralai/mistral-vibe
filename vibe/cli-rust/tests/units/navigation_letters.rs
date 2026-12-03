//! Navigation mode's letters on the composer title and the footer: shown throughout the mode, each activating its target.

use crossterm::event::KeyCode;
use vibe_rs::app::App;
use vibe_rs::focus::Focus;
use vibe_rs::rail::nav::{self, Chrome};
use vibe_rs::session_nav;
use vibe_rs::ui::composer_title::{self, Title};

use crate::feedback_support::notice_text;
use crate::navigation_mode::ready;
use crate::session_nav_support::{conversation, navigate, worked_turn};
use crate::support::{ctrl, press, redraw, rows, send_key};

fn screen(app: &mut App) -> String {
    rows(&redraw(app)).join("\n")
}

fn title_text(app: &App, width: u16) -> (String, Title) {
    let title = composer_title::title(app, width);
    let text = title
        .line
        .spans
        .iter()
        .map(|span| span.content.as_ref())
        .collect();
    (text, title)
}

fn cells(text: &str, (at, width): (u16, u16)) -> String {
    text.chars().skip(at.into()).take(width.into()).collect()
}

#[test]
fn the_letters_lead_each_title_and_footer_target_until_the_mode_ends() {
    let mut app = ready(App::default());
    send_key(&mut app, ctrl('x'));
    let shown = [
        "e mistral-medium-3.5 i [high]",
        "a ask",
        "w /tmp/project",
        "x ctx",
    ];
    for key in [None, Some(KeyCode::Right), Some(KeyCode::Down)] {
        if let Some(key) = key {
            press(&mut app, key);
        }
        let text = screen(&mut app);
        for shown in shown {
            assert!(text.contains(shown), "{shown:?} after {key:?} in {text}");
        }
    }
    press(&mut app, KeyCode::Esc);
    let text = screen(&mut app);
    assert!(text.contains("mistral-medium-3.5[high]"), "{text}");
    assert!(!text.contains("w /tmp/project"), "{text}");
}

#[tokio::test]
async fn each_letter_opens_its_target_picker() {
    let targets = [
        ('e', Focus::ModelPicker),
        ('i', Focus::ThinkingPicker),
        ('a', Focus::ModePicker),
        ('x', Focus::ContextApp),
    ];
    for (letter, focus) in targets {
        let mut app = ready(App::default());
        send_key(&mut app, ctrl('x'));
        redraw(&mut app);
        press(&mut app, KeyCode::Char(letter));
        assert_eq!(app.focus(), focus, "{letter}");
    }
}

#[test]
fn w_copies_the_cwd_and_the_letters_stay() {
    let mut app = ready(App::default());
    send_key(&mut app, ctrl('x'));
    redraw(&mut app);
    press(&mut app, KeyCode::Char('w'));
    assert_eq!(nav::focused(&app), Some(Chrome::Cwd));
    assert!(notice_text(&app).unwrap_or_default().contains("Copied"));
    assert!(nav::letters(&app));
}

#[test]
fn on_the_conversation_its_item_keys_and_the_letters_both_work() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    let text = screen(&mut app);
    assert!(text.contains("c copy"), "{text}");
    press(&mut app, KeyCode::Char('c'));
    assert!(session_nav::active(&app), "c copies the item");
    assert!(notice_text(&app).unwrap_or_default().contains("Copied"));

    press(&mut app, KeyCode::Char('e'));
    assert_eq!(app.focus(), Focus::ModelPicker);
    assert!(!session_nav::active(&app));
}

#[test]
fn a_narrow_title_drops_the_thinking_level_and_its_letter_with_the_cells_on_their_text() {
    let mut app = ready(App::default());
    send_key(&mut app, ctrl('x'));
    let (text, title) = title_text(&app, 40);
    assert_eq!(text, " e mistral-medium-3.5 · a ask ─");
    assert_eq!(cells(&text, title.model), "e mistral-medium-3.5");
    assert_eq!(title.thinking, 0);
    assert_eq!(cells(&text, title.mode), "a ask");

    let (text, title) = title_text(&app, 80);
    assert_eq!(cells(&text, title.model), "e mistral-medium-3.5 i [high]");
    assert_eq!(title.thinking, "i [high]".len() as u16);
}

#[test]
fn an_agent_prefix_stays_out_of_the_mode_cells() {
    let mut app = ready(App::default());
    app.agents.active.name = "reviewer".into();
    app.agents.active.display_name = "Reviewer".into();
    send_key(&mut app, ctrl('x'));
    let (text, title) = title_text(&app, 80);
    assert!(text.contains("· reviewer · a ask ─"), "{text:?}");
    assert_eq!(cells(&text, title.mode), "a ask");
}

#[test]
fn a_footer_without_context_shows_no_context_letter() {
    let mut app = ready(App::default());
    app.session.tokens = (0, 0);
    send_key(&mut app, ctrl('x'));
    let footer = rows(&redraw(&mut app)).pop().unwrap_or_default();
    assert!(footer.starts_with("w /tmp/project"), "{footer:?}");
    assert!(!footer.contains("x "), "{footer:?}");
}

#[test]
fn letters_leave_the_composer_targets_alone_while_a_window_is_open() {
    let mut app = ready(crate::rail::with_items(false));
    vibe_rs::rail::open(&mut app, &crate::support::stub(), vibe_rs::rail::Item::Goal);
    send_key(&mut app, ctrl('x'));
    assert!(!nav::letters(&app));
    press(&mut app, KeyCode::Char('a'));
    assert_ne!(app.focus(), Focus::ModePicker);
}

fn cursor_key(app: &App) -> Option<String> {
    session_nav::current(app).map(|item| item.key.clone())
}

/// What the event loop does after each key: prune, restore the cursor, then a frame.
fn settle(app: &mut App) {
    vibe_rs::rail::prune(app);
    nav::restore(app);
    redraw(app);
}

#[tokio::test]
async fn closing_a_picker_a_letter_opened_from_a_message_comes_back_to_it() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    press(&mut app, KeyCode::Char('k'));
    settle(&mut app);
    let message = cursor_key(&app);
    assert!(message.is_some());

    press(&mut app, KeyCode::Char('e'));
    settle(&mut app);
    assert_eq!(app.focus(), Focus::ModelPicker);
    press(&mut app, KeyCode::Esc);
    settle(&mut app);
    assert!(session_nav::active(&app), "back on the conversation");
    assert_eq!(cursor_key(&app), message);
}

#[test]
fn w_copies_the_cwd_and_the_cursor_stays_on_its_message() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    let message = cursor_key(&app);
    press(&mut app, KeyCode::Char('w'));
    settle(&mut app);
    assert!(notice_text(&app).unwrap_or_default().contains("Copied"));
    assert!(session_nav::active(&app));
    assert_eq!(cursor_key(&app), message);
}

#[test]
fn closing_a_window_a_letter_opened_from_the_footer_comes_back_to_the_footer() {
    let mut app = ready(crate::rail::with_items(false));
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Down);
    press(&mut app, KeyCode::Down);
    let footer = nav::focused(&app);
    assert!(
        matches!(footer, Some(Chrome::Cwd | Chrome::Context)),
        "{footer:?}"
    );

    press(&mut app, KeyCode::Char('g'));
    settle(&mut app);
    assert_eq!(app.focus(), Focus::RailWindow);
    press(&mut app, KeyCode::Esc);
    settle(&mut app);
    assert_eq!(app.focus(), Focus::Rail);
    assert_eq!(nav::focused(&app), footer);
}

#[test]
fn leaving_the_mode_forgets_where_a_letter_jumped_from() {
    let mut app = ready(crate::rail::with_items(false));
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Down);
    press(&mut app, KeyCode::Char('g'));
    assert!(app.rail.back.is_some());
    vibe_rs::rail::leave(&mut app);
    assert_eq!(app.rail.back, None);
}

#[test]
fn a_window_whose_chip_left_the_rail_still_returns_the_cursor_to_its_message() {
    let mut app = conversation(worked_turn(), true);
    app.goal.goal = crate::rail::with_items(false).goal.goal;
    redraw(&mut app);
    navigate(&mut app);
    let message = cursor_key(&app);
    press(&mut app, KeyCode::Char('g'));
    settle(&mut app);
    assert_eq!(app.focus(), Focus::RailWindow);

    app.goal.goal = None;
    settle(&mut app);
    assert!(
        session_nav::active(&app),
        "the mode stays, back on the conversation"
    );
    assert_eq!(cursor_key(&app), message);
}
