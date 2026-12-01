//! Collapsed pastes and image placeholders across composer round trips:
//! history and queue drafts, line deletion, undo, and rewind.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use vibe_rs::app::App;
use vibe_rs::input::handle_paste;
use vibe_rs::long_paste::placeholder;

use crate::support::{ctrl, press, send_key, type_text};

fn pastes(app: &App) -> Vec<String> {
    let input = &app.chat_input;
    input
        .mentions
        .spans(&input.input)
        .iter()
        .filter_map(|mention| mention.paste.as_deref().map(str::to_owned))
        .collect()
}

fn long(tag: &str) -> String {
    (0..12)
        .map(|number| format!("{tag} {number}"))
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn a_draft_keeps_its_collapsed_paste_through_history_recall() {
    let mut app = App::default();
    app.chat_input.history.add("earlier prompt");
    let paste = long("row");
    handle_paste(&mut app, paste.clone());
    press(&mut app, KeyCode::Home);

    press(&mut app, KeyCode::Up);
    assert_eq!(app.chat_input.input, "earlier prompt");
    press(&mut app, KeyCode::Down);

    assert_eq!(app.chat_input.input, placeholder(&paste));
    assert_eq!(pastes(&app), [paste.as_str()]);
    assert_eq!(app.chat_input.submitted_text(), paste);
}

#[test]
fn deleting_a_line_removes_that_lines_paste_not_the_next_one() {
    let mut app = App::default();
    let (first, second) = (long("aaa"), long("bbb"));
    assert_eq!(placeholder(&first), placeholder(&second));
    handle_paste(&mut app, first);
    send_key(&mut app, ctrl('j'));
    handle_paste(&mut app, second.clone());
    app.chat_input.cursor = placeholder(&second).len();

    send_key(
        &mut app,
        KeyEvent::new(
            KeyCode::Char('K'),
            KeyModifiers::CONTROL | KeyModifiers::SHIFT,
        ),
    );

    assert_eq!(pastes(&app), [second]);
}

#[test]
fn an_undo_checkpoint_taken_before_a_sync_keeps_the_placeholder() {
    let mut app = App::default();
    let paste = long("row");
    handle_paste(&mut app, paste.clone());
    let input = &mut app.chat_input;
    let before = vibe_rs::edit_history::Snapshot::capture(input);
    input.input.push_str(" dictated");
    input.cursor = input.input.len();

    input.record_edit(before, true, vibe_rs::clock::now());
    assert!(input.restore_edit(false));
    assert!(input.restore_edit(true));

    assert_eq!(input.submitted_text(), format!("{paste} dictated"));
}

#[test]
fn a_rewound_prompt_gets_its_resumed_images_back() {
    let mut app = App::default();
    let images = vec![vibe_rs::server::ImageAttachment {
        source: vibe_rs::server::ImageSource::Inline {
            data: "aW1hZ2U=".into(),
        },
        alias: "image".into(),
        mime_type: "image/png".into(),
    }];
    let text = "compare [Image #3]";
    app.chat_input.load_full_text(text.into());

    vibe_rs::inline_images::restore_placeholders(&mut app, text, &images);

    let attached = app.chat_input.pasted_images.attach(text, Vec::new());
    assert_eq!(attached.len(), 1);
    let vibe_rs::server::ImageSource::File { path } = &attached[0].source else {
        panic!("a restored image is a file");
    };
    assert_eq!(std::fs::read(path).expect("read back"), b"image");
    let spans = app.chat_input.mentions.spans(&app.chat_input.input);
    assert_eq!((spans[0].start, spans[0].end), (8, 18));
    assert_eq!(
        app.chat_input.pasted_images.register("/tmp/a.png", 0),
        "[Image #4]"
    );
    let _ = std::fs::remove_file(path);
}

#[test]
fn a_draft_starting_like_a_mode_prefix_keeps_its_mode_through_recall() {
    let mut app = App::default();
    app.chat_input.history.add("earlier prompt");
    let paste = format!("/var/log/{}", long("row"));
    handle_paste(&mut app, paste.clone());
    press(&mut app, KeyCode::Home);

    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Down);

    assert_eq!(app.chat_input.mode, vibe_rs::input_modes::InputMode::Prompt);
    assert_eq!(app.chat_input.input, placeholder(&paste));
    assert_eq!(pastes(&app), [paste.as_str()]);
}

#[test]
fn a_recalled_prompt_keeps_the_image_path_its_collapsed_paste_hides() {
    let mut app = App::default();
    let paste = format!("see /tmp/shot.png\n{}", long("row"));
    app.chat_input
        .collapsed_pastes
        .remember(paste.as_str().into());
    app.chat_input.history.add(&format!("look {paste}"));

    press(&mut app, KeyCode::Up);

    assert_eq!(
        app.chat_input.input,
        format!("look {}", placeholder(&paste))
    );
    assert_eq!(app.chat_input.submitted_text(), format!("look {paste}"));
}

#[test]
fn a_recalled_prompt_marks_its_known_image_placeholders() {
    let mut app = App::default();
    let label = app.chat_input.pasted_images.register("/tmp/a.png", 0);
    app.chat_input.history.add(&format!("see {label}"));

    press(&mut app, KeyCode::Up);

    let input = &app.chat_input;
    let spans = input.mentions.spans(&input.input);
    assert_eq!((spans[0].start, spans[0].end), (4, 4 + label.len()));
}

#[test]
fn a_large_paste_stays_undoable() {
    let mut app = App::default();
    let paste = "x".repeat(2_200_000);
    handle_paste(&mut app, paste.clone());
    press(&mut app, KeyCode::Char('y'));

    send_key(
        &mut app,
        KeyEvent::new(KeyCode::Char('z'), KeyModifiers::SUPER),
    );

    assert_eq!(app.chat_input.input, placeholder(&paste));
    assert_eq!(pastes(&app), [paste.as_str()]);
}

#[test]
fn a_rewound_placeholder_names_the_rewound_image_not_an_older_paste() {
    let mut app = App::default();
    let label = app.chat_input.pasted_images.register("/tmp/older.png", 0);
    let images = vec![vibe_rs::server::ImageAttachment {
        source: vibe_rs::server::ImageSource::File {
            path: "/tmp/rewound.png".into(),
        },
        alias: "image".into(),
        mime_type: "image/png".into(),
    }];
    let text = format!("compare {label}");
    app.chat_input.load_full_text(text.clone());

    vibe_rs::inline_images::restore_placeholders(&mut app, &text, &images);

    let attached = app.chat_input.pasted_images.attach(&text, Vec::new());
    assert_eq!(
        attached[0].source,
        vibe_rs::server::ImageSource::File {
            path: "/tmp/rewound.png".into()
        }
    );
}

fn recalled(paste: &str, entry: &str) -> App {
    let mut app = App::default();
    let input = &mut app.chat_input;
    input.collapsed_pastes.remember(paste.into());
    input.history.add(entry);
    press(&mut app, KeyCode::Up);
    app
}

#[test]
fn a_recalled_prompt_keeps_its_image_paths_as_sent() {
    let paste = long("row");
    let label = placeholder(&paste);

    let prompt = recalled(
        &paste,
        &format!("compare /tmp/a.png{paste} and /tmp/b.png then"),
    );
    assert_eq!(
        prompt.chat_input.input,
        format!("compare /tmp/a.png{label} and /tmp/b.png then")
    );
    assert_eq!(pastes(&prompt), [paste.as_str()]);

    let shell = recalled(&paste, &format!("!cat /tmp/c.png {paste}"));
    assert_eq!(shell.chat_input.input, format!("cat /tmp/c.png {label}"));
}

#[test]
fn moving_within_history_keeps_the_draft_for_when_recall_ends() {
    let mut app = App::default();
    app.completion.skills = vec![vibe_rs::skill::Skill::new("lint", "Run the linters.")];
    app.chat_input.history.add("first");
    app.chat_input.history.add("second");
    type_text(&mut app, "run /li");
    press(&mut app, KeyCode::Tab);
    press(&mut app, KeyCode::Home);

    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Up);
    assert_eq!(app.chat_input.input, "first");
    press(&mut app, KeyCode::Down);
    assert_eq!(app.chat_input.input, "second");
    press(&mut app, KeyCode::Down);

    let input = &app.chat_input;
    assert_eq!(input.input, "run /lint ");
    let spans = input.mentions.spans(&input.input);
    assert_eq!((spans[0].start, spans[0].end), (4, 9));
}
