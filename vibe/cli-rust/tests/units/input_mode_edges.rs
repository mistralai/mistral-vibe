//! Composer mode edges: literal-looking pastes, undo of a mode switch, submitted whitespace.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use vibe_rs::app::App;
use vibe_rs::input;
use vibe_rs::input_modes::{classify_submitted, submitted_value, ClassifiedInput, InputMode};
use vibe_rs::skill::Skill;
use vibe_rs::voice::VoiceEvent;

use crate::support::send_key;

#[test]
fn pastes_that_only_look_prefixed_stay_literal_prompts() {
    for (pasted, mode) in [
        ("![diagram](https://example.com/a.png)", InputMode::Prompt),
        ("/* block comment */", InputMode::Prompt),
        ("/** doc */", InputMode::Prompt),
        ("/Users/me/notes.md", InputMode::Prompt),
        ("/tmp", InputMode::Slash),
        ("/vibe:skill-creator now", InputMode::Slash),
        ("!git status", InputMode::Bash),
        ("/", InputMode::Slash),
        ("&mut self", InputMode::Prompt),
    ] {
        let mut app = App::default();
        input::handle_paste(&mut app, pasted.to_owned());
        assert_eq!(app.chat_input.mode, mode, "{pasted:?}");
        assert_eq!(app.chat_input.full_text(), pasted, "{pasted:?}");
    }
}

#[test]
fn dictation_never_switches_the_mode() {
    let mut app = App::default();

    app.apply_voice_event(VoiceEvent::TextDelta("/".to_owned()));
    app.apply_voice_event(VoiceEvent::TextDelta("usr/local/bin".to_owned()));

    assert_eq!(app.chat_input.mode, InputMode::Prompt);
    assert_eq!(app.chat_input.input, "/usr/local/bin");
}

#[test]
fn undo_after_typing_a_mode_over_selected_text_restores_it() {
    let mut app = App::default();
    input::handle_paste(&mut app, "draft".to_owned());
    app.chat_input.anchor = Some(0);

    send_key(&mut app, KeyCode::Char('!').into());
    assert_eq!(
        (app.chat_input.mode, app.chat_input.input.as_str()),
        (InputMode::Bash, "")
    );

    assert!(app.chat_input.restore_edit(false));
    assert_eq!(
        (app.chat_input.mode, app.chat_input.input.as_str()),
        (InputMode::Prompt, "draft")
    );
}

#[test]
fn modified_backspace_at_the_start_also_leaves_the_mode() {
    let mut app = App::default();
    app.chat_input.load_full_text("/config".to_owned());
    app.chat_input.cursor = 0;

    send_key(
        &mut app,
        KeyEvent::new(KeyCode::Backspace, KeyModifiers::ALT),
    );

    assert_eq!(
        (app.chat_input.mode, app.chat_input.input.as_str()),
        (InputMode::Prompt, "config")
    );
}

#[test]
fn shift_backspace_on_an_empty_shell_input_returns_to_prompt_mode() {
    let mut app = App::default();
    app.chat_input.mode = InputMode::Bash;

    send_key(
        &mut app,
        KeyEvent::new(KeyCode::Backspace, KeyModifiers::SHIFT),
    );

    assert_eq!(
        (app.chat_input.mode, app.chat_input.input.as_str()),
        (InputMode::Prompt, "")
    );
}

#[test]
fn a_literal_leading_skill_keeps_its_skill_classification() {
    let skills = vec![Skill::new("review-pr", "Review the PR")];

    assert_eq!(
        classify_submitted(InputMode::Prompt, " /review-pr now", &skills),
        ClassifiedInput::Skill {
            command: " /review-pr now".to_owned(),
            name: "review-pr".to_owned(),
        }
    );
    assert_eq!(
        classify_submitted(InputMode::Prompt, "/config", &skills),
        ClassifiedInput::Prompt {
            text: "/config".to_owned()
        }
    );
}

#[test]
fn leading_blank_lines_before_a_literal_prefix_collapse_to_one_space() {
    assert_eq!(
        submitted_value(InputMode::Prompt, "\n\n  /help\n"),
        " /help"
    );
    assert_eq!(submitted_value(InputMode::Prompt, "/help "), "/help");
    assert_eq!(submitted_value(InputMode::Prompt, "\n hello"), "hello");
}

#[test]
fn a_bare_slash_never_expands_a_skill() {
    let skills = vec![Skill::new("my-skill", "Do the thing.")];
    let bare_slash = ClassifiedInput::Prompt {
        text: "/".to_owned(),
    };

    assert_eq!(
        classify_submitted(InputMode::Slash, "/", &skills),
        bare_slash
    );
    assert_eq!(
        classify_submitted(InputMode::Prompt, "/", &skills),
        bare_slash
    );
}

#[test]
fn typing_after_the_start_switch_prepends_to_the_kept_text() {
    let mut app = App::default();
    app.chat_input.input = "config".into();
    app.chat_input.cursor = 0;

    send_key(&mut app, KeyCode::Char('/').into());
    assert_eq!(app.chat_input.mode, InputMode::Slash);
    assert_eq!(app.chat_input.input, "config");

    // The caret stays at the start, the mirror of Backspace there leaving the mode.
    send_key(&mut app, KeyCode::Char('x').into());
    assert_eq!(app.chat_input.input, "xconfig");
    assert_eq!(app.chat_input.cursor, 1);
}

#[test]
fn the_start_switch_skips_text_that_already_starts_with_a_mode_character() {
    for (kept, key, inserted) in [
        ("/tmp/foo", '/', "//tmp/foo"),
        ("!ls", '/', "/!ls"),
        ("/config", '!', "!/config"),
    ] {
        let mut app = App::default();
        app.chat_input.input = kept.into();
        app.chat_input.cursor = 0;

        send_key(&mut app, KeyCode::Char(key).into());
        assert_eq!(app.chat_input.mode, InputMode::Prompt, "{kept}");
        assert_eq!(app.chat_input.input, inserted, "{kept}");
    }
}
