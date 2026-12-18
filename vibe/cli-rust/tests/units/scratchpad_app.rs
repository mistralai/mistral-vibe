//! `/scratchpad` app: the read answer keeps the highlighted and shown note,
//! keys move between the list and a note, `o` hands a read-only copy to the
//! external editor, and the list, note and empty states render.

use std::sync::Arc;

use crossterm::event::KeyCode;
use vibe_rs::app::{App, Status};
use vibe_rs::scratchpad::{apply_event, session_changed, Event, Note, Notes};

use crate::support::{press, render, rows};

fn note(path: &str, content: &str) -> Note {
    Note {
        path: path.to_owned(),
        content: content.to_owned(),
        truncated: false,
    }
}

fn notes(paths: &[&str]) -> Notes {
    Notes {
        files: paths.iter().map(|path| note(path, "text")).collect(),
        omitted_files: 0,
    }
}

/// An app with the scratchpad open on `files`, as after a first read.
fn open_on(files: Notes) -> App {
    let mut app = App::default();
    app.set_status(Status::Ready);
    app.scratchpad.open = true;
    app.scratchpad.generation = 1;
    apply_event(&mut app, 1, Event::Read(Ok(files)));
    app
}

fn scroll(app: &App) -> usize {
    app.scratchpad.reader.as_ref().unwrap().pane.scroll
}

fn screen(app: &mut App) -> String {
    let buffer = render(80, 24, |frame| app.draw(frame));
    rows(&buffer).join("\n")
}

#[test]
fn a_refresh_keeps_the_highlighted_and_shown_note_on_their_path() {
    let mut app = open_on(notes(&["a.md", "b.md", "c.md"]));
    press(&mut app, KeyCode::Down);
    press(&mut app, KeyCode::Enter);
    app.scratchpad.generation = 2;
    apply_event(
        &mut app,
        2,
        Event::Read(Ok(notes(&["0.md", "a.md", "b.md"]))),
    );
    assert_eq!(app.scratchpad.list.selected(), 2);
    assert_eq!(
        app.scratchpad.reader.as_ref().map(|reader| reader.index),
        Some(2)
    );
}

#[test]
fn a_refresh_that_drops_the_shown_note_returns_to_the_list() {
    let mut app = open_on(notes(&["a.md", "b.md"]));
    press(&mut app, KeyCode::Down);
    press(&mut app, KeyCode::Enter);
    app.scratchpad.generation = 2;
    apply_event(&mut app, 2, Event::Read(Ok(notes(&["a.md"]))));
    assert!(app.scratchpad.reader.is_none());
    assert_eq!(app.scratchpad.list.selected(), 0);
}

#[test]
fn a_stale_answer_is_dropped() {
    let mut app = open_on(notes(&["a.md"]));
    app.scratchpad.generation = 3;
    apply_event(&mut app, 2, Event::Read(Ok(notes(&["old.md"]))));
    assert_eq!(app.scratchpad.notes.as_ref().unwrap().files[0].path, "a.md");
}

#[test]
fn a_failed_refresh_keeps_the_notes_and_shows_a_notice() {
    let mut app = open_on(notes(&["a.md"]));
    app.scratchpad.generation = 2;
    apply_event(&mut app, 2, Event::Read(Err("boom".to_owned())));
    assert!(app.scratchpad.notes.is_some());
    assert!(app.scratchpad.error.is_none());
    assert_eq!(app.scratchpad.notice.as_deref(), Some("boom"));
}

#[test]
fn a_failed_first_read_shows_the_error() {
    let mut app = App::default();
    app.scratchpad.open = true;
    app.scratchpad.generation = 1;
    apply_event(&mut app, 1, Event::Read(Err("boom".to_owned())));
    assert!(app.scratchpad.notes.is_none());
    assert_eq!(app.scratchpad.error.as_deref(), Some("boom"));
}

#[test]
fn the_list_wraps_and_esc_from_a_note_keeps_the_selection() {
    let mut app = open_on(notes(&["a.md", "b.md", "c.md"]));
    press(&mut app, KeyCode::Char('k'));
    assert_eq!(app.scratchpad.list.selected(), 2);
    press(&mut app, KeyCode::Char('j'));
    press(&mut app, KeyCode::Char('j'));
    press(&mut app, KeyCode::Enter);
    assert_eq!(
        app.scratchpad.reader.as_ref().map(|reader| reader.index),
        Some(1)
    );
    press(&mut app, KeyCode::Esc);
    assert!(app.scratchpad.open);
    assert!(app.scratchpad.reader.is_none());
    assert_eq!(app.scratchpad.list.selected(), 1);
    press(&mut app, KeyCode::Esc);
    assert!(!app.scratchpad.open);
}

#[test]
fn a_note_scrolls_within_its_rendered_lines() {
    let content = (1..=60)
        .map(|line| format!("line {line}"))
        .collect::<Vec<_>>()
        .join("\n");
    let mut app = open_on(Notes {
        files: vec![note("long.md", &content)],
        omitted_files: 0,
    });
    press(&mut app, KeyCode::Enter);
    let first = screen(&mut app);
    assert!(first.contains("Scratchpad · long.md"), "{first}");
    assert!(
        first.contains("line 1\n") || first.contains("line 1 "),
        "{first}"
    );
    press(&mut app, KeyCode::Char('k'));
    assert_eq!(scroll(&app), 0);
    press(&mut app, KeyCode::Char('j'));
    assert_eq!(scroll(&app), 1);
    press(&mut app, KeyCode::End);
    let pane = app.scratchpad.reader.as_ref().unwrap().pane;
    let last = pane.lines - pane.visible;
    assert_eq!(pane.scroll, last);
    press(&mut app, KeyCode::Down);
    assert_eq!(scroll(&app), last);
    assert!(screen(&mut app).contains("line 60"));
    press(&mut app, KeyCode::PageUp);
    assert_eq!(scroll(&app), last - pane.visible);
    press(&mut app, KeyCode::Home);
    assert_eq!(scroll(&app), 0);
}

#[cfg(unix)]
fn mode(file: &std::path::Path) -> u32 {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(file).unwrap().permissions().mode() & 0o777
}

/// Press `o` and return the file handed to the editor, as the event loop takes it.
fn open_copy(app: &mut App) -> std::path::PathBuf {
    press(app, KeyCode::Char('o'));
    app.external_editor_file.take().expect("an editor file")
}

#[cfg(unix)]
#[test]
fn o_hands_a_read_only_copy_that_outlives_the_editor_until_the_session_changes() {
    let mut app = open_on(Notes {
        files: vec![note("research/api.md", "the notes\n"), note("b.md", "b")],
        omitted_files: 0,
    });
    let first = open_copy(&mut app);
    assert_eq!(first.file_name().unwrap(), "api.md");
    assert_eq!(std::fs::read_to_string(&first).unwrap(), "the notes\n");
    assert_eq!(mode(&first), 0o444);
    press(&mut app, KeyCode::Down);
    let second = open_copy(&mut app);
    // An editor that returned at once may still be reading the first copy.
    assert!(first.exists() && second.exists());
    assert_eq!(mode(&second), 0o444);
    press(&mut app, KeyCode::Esc);
    assert!(first.exists(), "closing the app keeps the copies");
    session_changed(&mut app);
    assert!(!first.parent().unwrap().exists());
    assert!(!second.parent().unwrap().exists());
}

#[test]
fn a_cut_notes_editor_copy_ends_with_the_notice_the_panel_shows() {
    let mut app = open_on(Notes {
        files: vec![Note {
            truncated: true,
            ..note("dump.json", "{\"items\": [1, 2\n")
        }],
        omitted_files: 0,
    });
    let file = open_copy(&mut app);
    assert_eq!(
        std::fs::read_to_string(&file).unwrap(),
        "{\"items\": [1, 2\n\nThe rest of this note is not shown: the view reached its size limit.\n"
    );
}

#[test]
fn the_editor_copies_go_when_vibe_exits() {
    let mut app = open_on(notes(&["a.md"]));
    let file = open_copy(&mut app);
    assert!(file.exists());
    drop(app);
    assert!(!file.parent().unwrap().exists());
}

#[test]
fn a_line_longer_than_the_box_folds_so_its_end_shows() {
    let long = format!("https://example.com/{}END", "a".repeat(200));
    let mut app = open_on(Notes {
        files: vec![note("links.md", &long)],
        omitted_files: 0,
    });
    press(&mut app, KeyCode::Enter);
    let text = screen(&mut app);
    assert!(text.contains("aEND"), "{text}");
}

#[test]
fn the_line_count_matches_the_lines_the_note_shows() {
    let mut app = open_on(Notes {
        files: vec![note("crlf.md", "one\r\ntwo\r\n\n\n"), note("empty.md", "")],
        omitted_files: 0,
    });
    let text = screen(&mut app);
    assert!(text.contains("2 lines"), "{text}");
    assert!(text.contains("0 lines"), "{text}");
    press(&mut app, KeyCode::Enter);
    let pane = |app: &mut App| {
        screen(app);
        app.scratchpad.reader.as_ref().unwrap().pane
    };
    assert_eq!(pane(&mut app).lines, 2);
}

#[tokio::test]
async fn r_in_a_note_rereads_and_shows_the_new_text_of_the_same_note() {
    let mut app = open_on(Notes {
        files: vec![note("plan.md", "old plan")],
        omitted_files: 0,
    });
    app.session.session_id = Some("root".to_owned());
    press(&mut app, KeyCode::Enter);
    assert!(screen(&mut app).contains("old plan"));
    let (client, mut frames) = vibe_rs::server::Client::stub_answering();
    let key = crate::support::key(KeyCode::Char('r'));
    vibe_rs::scratchpad::handle_key(&mut app, &Arc::new(client), key);
    let frame = frames.recv().await.expect("a scratchpad read is sent");
    assert_eq!(frame["method"], "session/scratchpad/read");
    let generation = app.scratchpad.generation;
    let fresh = Notes {
        files: vec![note("a.md", "new"), note("plan.md", "new plan")],
        omitted_files: 0,
    };
    apply_event(&mut app, generation, Event::Read(Ok(fresh)));
    let text = screen(&mut app);
    assert!(text.contains("Scratchpad · plan.md"), "{text}");
    assert!(text.contains("new plan"), "{text}");
    assert!(!text.contains("old plan"), "{text}");
    assert!(text.contains("r refresh"), "{text}");
}

#[test]
fn the_list_shows_line_counts_partial_and_omitted_notes() {
    let mut app = open_on(Notes {
        files: vec![
            note("plan.md", "one\ntwo"),
            Note {
                truncated: true,
                ..note("big.md", "cut")
            },
        ],
        omitted_files: 3,
    });
    let text = screen(&mut app);
    assert!(text.contains("plan.md"), "{text}");
    assert!(text.contains("2 lines"), "{text}");
    assert!(text.contains("1 line, partial"), "{text}");
    assert!(
        text.contains("3 more notes not shown: the view reached its size limit."),
        "{text}"
    );
    assert!(text.contains("Enter view"), "{text}");
}

#[test]
fn an_empty_scratchpad_says_so_and_offers_only_refresh_and_close() {
    let mut app = open_on(Notes::default());
    let text = screen(&mut app);
    assert!(
        text.contains("The agent has not saved any notes in this session."),
        "{text}"
    );
    assert!(!text.contains("Enter view"), "{text}");
    assert!(text.contains("r refresh"), "{text}");
}

#[test]
fn the_app_says_it_is_reading_until_the_answer_arrives() {
    let mut app = App::default();
    app.set_status(Status::Ready);
    app.scratchpad.open = true;
    let text = screen(&mut app);
    assert!(text.contains("Reading the scratchpad…"), "{text}");
}

#[tokio::test]
async fn the_command_reads_the_main_session_scratchpad() {
    let mut app = App::default();
    app.session.session_id = Some("root".to_owned());
    let (client, mut frames) = vibe_rs::server::Client::stub_answering();
    vibe_rs::scratchpad::open(&mut app, &Arc::new(client));
    let frame = frames.recv().await.expect("a scratchpad read is sent");
    assert_eq!(frame["method"], "session/scratchpad/read");
    assert_eq!(frame["params"]["sessionId"], "root");
    assert!(app.scratchpad.open);
}

/// The app drawn on an 80-column terminal `height` rows tall: its rows and the box it was given.
fn short_screen(app: &mut App, height: u16) -> (Vec<String>, ratatui::layout::Rect) {
    let buffer = render(80, height, |frame| app.draw(frame));
    let (_, area) = app.view.bottom_app.expect("the scratchpad box");
    (rows(&buffer), area)
}

/// A note or a list longer than `u16::MAX` rows still fills the box: its row count is not cut
/// down to the remainder past 65,536.
#[test]
fn a_note_or_list_past_65535_rows_keeps_the_full_box() {
    let tall = |app: &mut App| short_screen(app, 24).1.height;
    let mut short_note = open_on(Notes {
        files: vec![note("long.md", &"line\n".repeat(100))],
        omitted_files: 0,
    });
    press(&mut short_note, KeyCode::Enter);
    let full = tall(&mut short_note);

    let mut blank_note = open_on(Notes {
        files: vec![note("blank.md", &format!("{}end", "\n".repeat(65_540)))],
        omitted_files: 0,
    });
    press(&mut blank_note, KeyCode::Enter);
    assert_eq!(tall(&mut blank_note), full);

    let paths: Vec<String> = (0..65_540).map(|n| format!("n{n}")).collect();
    let paths: Vec<&str> = paths.iter().map(String::as_str).collect();
    let mut long_list = open_on(notes(&paths));
    assert_eq!(tall(&mut long_list), full);
}

/// On a short terminal the box keeps its hints and bottom border, and scrolls only the rows it shows.
#[test]
fn a_short_terminal_keeps_the_note_inside_its_box() {
    let long = (1..=60)
        .map(|line| format!("line {line}"))
        .collect::<Vec<_>>()
        .join("\n");
    let mut app = open_on(Notes {
        files: vec![note("long.md", &long)],
        omitted_files: 0,
    });
    press(&mut app, KeyCode::Enter);
    for height in [12, 14, 16, 24] {
        let (rows, area) = short_screen(&mut app, height);
        let bottom = &rows[usize::from(area.bottom() - 1)];
        assert!(bottom.trim_start().starts_with('└'), "{height}: {rows:#?}");
        let hints = &rows[usize::from(area.bottom() - 2)];
        assert!(hints.contains("Esc back"), "{height}: {rows:#?}");
        let shown = rows.iter().filter(|row| row.contains("line ")).count();
        let pane = app.scratchpad.reader.as_ref().unwrap().pane;
        assert_eq!(pane.visible, shown, "{height}: {rows:#?}");
    }
}

#[test]
fn a_short_terminal_keeps_the_list_and_its_omitted_line_inside_the_box() {
    let paths: Vec<String> = (1..=30).map(|n| format!("note-{n:02}.md")).collect();
    let paths: Vec<&str> = paths.iter().map(String::as_str).collect();
    let mut app = open_on(Notes {
        omitted_files: 2,
        ..notes(&paths)
    });
    for height in [13, 14, 16, 24] {
        let (rows, area) = short_screen(&mut app, height);
        let bottom = &rows[usize::from(area.bottom() - 1)];
        assert!(bottom.trim_start().starts_with('└'), "{height}: {rows:#?}");
        let hints = &rows[usize::from(area.bottom() - 2)];
        assert!(hints.contains("Esc close"), "{height}: {rows:#?}");
        let inside = &rows[usize::from(area.y)..usize::from(area.bottom())];
        assert!(
            inside
                .iter()
                .any(|row| row.contains("2 more notes not shown")),
            "{height}: {rows:#?}"
        );
        let listed = rows.iter().filter(|row| row.contains("note-")).count();
        assert!(listed >= 1, "{height}: {rows:#?}");
    }
}

/// With a turn running, a goal waiting for its resume choice, the omitted-notes line and a
/// notice, the panel keeps to the rows the transcript's last two, the loading row, the goal row
/// and the footer leave, and shows a whole box or none.
#[test]
fn the_panel_never_takes_the_transcript_loading_goal_or_footer_rows() {
    let paths: Vec<String> = (1..=30).map(|n| format!("note-{n:02}.md")).collect();
    let paths: Vec<&str> = paths.iter().map(String::as_str).collect();
    let mut app = open_on(Notes {
        omitted_files: 2,
        ..notes(&paths)
    });
    app.scratchpad.notice = Some("Could not copy the note for the editor: denied".to_owned());
    app.goal.goal = Some(
        serde_json::from_value(serde_json::json!({
            "goalId": "goal-1", "revision": 1, "objective": "Ship it", "status": "paused",
            "tokenBudget": 50000, "tokensUsed": 100, "timeUsedSeconds": 10,
        }))
        .unwrap(),
    );
    app.goal.resume_prompt = true;
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    let mut drawn = 0;
    for height in 6..=24u16 {
        let (rows, area) = short_screen(&mut app, height);
        let row_of = |text: &str| rows.iter().position(|row| row.contains(text));
        let loading = row_of("Generating").expect("the loading row shows");
        let goal = row_of("Goal Ship it").expect("the goal row shows");
        assert!(
            loading >= 2,
            "{height}: the transcript keeps two rows: {rows:#?}"
        );
        assert!(goal < usize::from(area.y), "{height}: {rows:#?}");
        assert!(
            area.bottom() < height,
            "{height}: the footer row is kept: {rows:#?}"
        );
        let inside = &rows[usize::from(area.y)..usize::from(area.bottom())];
        if inside.iter().any(|row| row.contains("Scratchpad")) {
            let bottom = &rows[usize::from(area.bottom() - 1)];
            assert!(bottom.trim_start().starts_with('└'), "{height}: {rows:#?}");
            let hints = &rows[usize::from(area.bottom() - 2)];
            assert!(hints.contains("Esc close"), "{height}: {rows:#?}");
            for line in ["2 more notes not shown", "Could not copy the note"] {
                assert!(
                    inside.iter().any(|row| row.contains(line)),
                    "{height}: {rows:#?}"
                );
            }
            drawn += 1;
        }
    }
    assert!(drawn > 0, "the box shows on the taller screens");
}
