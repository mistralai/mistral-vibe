//! Accepted composer mentions: coloring spans, atomic caret moves and deletes.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use vibe_rs::app::App;
use vibe_rs::input::handle_paste;
use vibe_rs::skill::Skill;

use crate::support::{ctrl, press, send_key, type_text};

fn new_app() -> App {
    let mut app = App::default();
    app.completion.skills = vec![
        Skill::new("lint", "Run the linters."),
        Skill::new("code-review", "Review the change."),
    ];
    app
}

fn mentions(app: &App) -> Vec<(usize, usize)> {
    let input = &app.chat_input;
    input
        .mentions
        .spans(&input.input)
        .iter()
        .map(|mention| (mention.start, mention.end))
        .collect()
}

fn with_accepted_lint() -> App {
    let mut app = new_app();
    type_text(&mut app, "run /li");
    press(&mut app, KeyCode::Tab);
    app
}

#[tokio::test]
async fn accepting_a_completion_marks_the_mention() {
    let app = with_accepted_lint();

    assert_eq!(app.chat_input.input, "run /lint ");
    assert_eq!(mentions(&app), [(4, 9)]);
}

#[tokio::test]
async fn escape_keeps_the_typed_text_plain() {
    let mut app = new_app();
    type_text(&mut app, "run /lint");
    press(&mut app, KeyCode::Esc);
    type_text(&mut app, " now");

    assert_eq!(app.chat_input.input, "run /lint now");
    assert!(mentions(&app).is_empty());
}

#[tokio::test]
async fn backspace_at_the_end_of_a_mention_deletes_it_whole() {
    let mut app = with_accepted_lint();

    press(&mut app, KeyCode::Backspace);
    assert_eq!(app.chat_input.input, "run /lint");
    assert_eq!(mentions(&app), [(4, 9)]);

    press(&mut app, KeyCode::Backspace);
    assert_eq!(app.chat_input.input, "run ");
    assert_eq!(app.chat_input.cursor, 4);
    assert!(mentions(&app).is_empty());
}

#[tokio::test]
async fn delete_before_a_mention_and_word_delete_remove_it_whole() {
    let mut app = with_accepted_lint();
    press(&mut app, KeyCode::Left);
    press(&mut app, KeyCode::Left);
    assert_eq!(app.chat_input.cursor, 4);

    press(&mut app, KeyCode::Delete);
    assert_eq!(app.chat_input.input, "run  ");

    let mut app = with_accepted_lint();
    press(&mut app, KeyCode::Backspace);
    send_key(&mut app, ctrl('w'));
    assert_eq!(app.chat_input.input, "run ");
}

#[tokio::test]
async fn the_caret_jumps_over_a_mention() {
    let mut app = with_accepted_lint();
    press(&mut app, KeyCode::Left);
    assert_eq!(app.chat_input.cursor, 9);

    press(&mut app, KeyCode::Left);
    assert_eq!(app.chat_input.cursor, 4);

    press(&mut app, KeyCode::Right);
    assert_eq!(app.chat_input.cursor, 9);
}

#[tokio::test]
async fn a_selection_touching_a_mention_covers_it_whole() {
    let mut app = with_accepted_lint();
    press(&mut app, KeyCode::Backspace);
    send_key(&mut app, KeyEvent::new(KeyCode::Left, KeyModifiers::SHIFT));
    type_text(&mut app, "x");

    assert_eq!(app.chat_input.input, "run x");
    assert!(mentions(&app).is_empty());
}

#[tokio::test]
async fn text_glued_to_a_mention_turns_it_back_into_plain_text() {
    let mut app = with_accepted_lint();
    press(&mut app, KeyCode::Backspace);
    type_text(&mut app, "s");

    assert_eq!(app.chat_input.input, "run /lints");
    assert!(mentions(&app).is_empty());
}

#[tokio::test]
async fn a_placeholder_glued_to_the_next_word_keeps_its_hidden_text() {
    let mut app = new_app();
    let pasted = (0..30)
        .map(|number| format!("line {number}"))
        .collect::<Vec<_>>()
        .join("\n");
    handle_paste(&mut app, pasted.clone());
    type_text(&mut app, " summarize");
    for _ in 0.."summarize".len() {
        press(&mut app, KeyCode::Left);
    }

    press(&mut app, KeyCode::Backspace);

    let label = vibe_rs::long_paste::placeholder(&pasted);
    assert_eq!(app.chat_input.input, format!("{label}summarize"));
    assert_eq!(mentions(&app), [(0, label.len())]);
    assert_eq!(
        app.chat_input.submitted_text(),
        format!("{pasted}summarize")
    );
}

#[tokio::test]
async fn edits_before_a_mention_shift_it() {
    let mut app = with_accepted_lint();
    press(&mut app, KeyCode::Home);
    type_text(&mut app, "please ");

    assert_eq!(app.chat_input.input, "please run /lint ");
    assert_eq!(mentions(&app), [(11, 16)]);
}

#[tokio::test]
async fn undo_restores_a_deleted_mention() {
    let mut app = with_accepted_lint();
    press(&mut app, KeyCode::Backspace);
    press(&mut app, KeyCode::Backspace);
    send_key(
        &mut app,
        KeyEvent::new(KeyCode::Char('z'), KeyModifiers::SUPER),
    );

    assert_eq!(app.chat_input.input, "run /lint ");
    assert_eq!(mentions(&app), [(4, 9)]);
}

#[tokio::test]
async fn a_pasted_image_path_becomes_a_placeholder_mention() {
    let mut app = new_app();
    type_text(&mut app, "see");
    handle_paste(&mut app, "/tmp/shot.png".into());

    assert_eq!(app.chat_input.input, "see [Image #1] ");
    assert_eq!(mentions(&app), [(4, 14)]);
}

#[tokio::test]
async fn a_shell_command_keeps_a_pasted_image_path() {
    let mut app = new_app();
    app.chat_input.mode = vibe_rs::input_modes::InputMode::Bash;
    type_text(&mut app, "open ");
    handle_paste(&mut app, "/tmp/shot.png".into());

    assert_eq!(app.chat_input.input, "open /tmp/shot.png");
    assert!(mentions(&app).is_empty());
}

#[tokio::test]
async fn clearing_the_composer_forgets_its_mentions() {
    let mut app = with_accepted_lint();
    app.chat_input.clear();
    app.chat_input.sync_mentions();

    assert!(mentions(&app).is_empty());
}

fn long_text() -> String {
    (0..12)
        .map(|number| format!("row {number}"))
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn text_starting_like_a_placeholder_typed_before_it_keeps_the_placeholder() {
    let mut app = new_app();
    let paste = long_text();
    handle_paste(&mut app, paste.clone());
    press(&mut app, KeyCode::Home);

    type_text(&mut app, "[");

    let label = vibe_rs::long_paste::placeholder(&paste);
    assert_eq!(app.chat_input.input, format!("[{label}"));
    assert_eq!(mentions(&app), [(1, 1 + label.len())]);
    assert_eq!(app.chat_input.submitted_text(), format!("[{paste}"));

    press(&mut app, KeyCode::Backspace);

    assert_eq!(app.chat_input.input, label);
    assert_eq!(mentions(&app), [(0, label.len())]);
}

#[test]
fn a_second_collapsed_paste_before_the_first_keeps_both() {
    let mut app = new_app();
    let first = long_text();
    let second = format!("{}!", long_text());
    handle_paste(&mut app, first.clone());
    press(&mut app, KeyCode::Home);

    handle_paste(&mut app, second.clone());

    assert_eq!(mentions(&app).len(), 2);
    assert_eq!(app.chat_input.submitted_text(), format!("{second}{first}"));
}
