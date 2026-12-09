//! Regression tests for transcript search edge cases: truncation, clicks, opens_unfolded, diffs, wrapping, narrow clip.

use crossterm::event::KeyCode;
use ratatui::style::Modifier;
use serde_json::json;
use vibe_rs::transcript_search;

use crate::session_nav_support::{conversation, worked_turn};
use crate::support::{click, message, press, redraw, render, rows};

#[test]
fn snippet_clamps_long_matches_at_ellipsis_boundary_without_panicking() {
    for extra in [1usize, 2, 10] {
        // 140-char snippet cap with trailing '…' (3 bytes): `slice_end = 139`, match crosses it by `extra` bytes.
        let needle = "a".repeat(139 + extra);
        let body = format!("{needle} tail");
        let entries = vec![message("u1", "user", &body)];
        let app = conversation(entries, false);
        let (index, hits) = transcript_search::index::search(&app.view.transcript, &needle, false);
        assert_eq!(hits.len(), 1);
        let (snippet, start, end) = index.snippet(&hits[0]);
        assert!(snippet.is_char_boundary(start));
        assert!(snippet.is_char_boundary(end));
        assert!(snippet.ends_with('…'));
        assert!(!snippet[start..end].contains('…'));
    }
}

#[test]
fn clicking_result_row_keeps_search_field_focused_for_typing() {
    let entries = vec![
        message("u1", "user", "alpha first"),
        message("a1", "assistant", "alpha second"),
    ];
    let mut app = conversation(entries, false);
    transcript_search::command(&mut app, "alpha");
    redraw(&mut app);

    let area = app.transcript_search.list_area;
    assert!(area.height >= 2);
    click(&mut app, area.x + 2, area.y);
    assert_eq!(app.transcript_search.list.selected(), 0);
    assert!(app.transcript_search.search.focused);
    assert!(transcript_search::typing(&app));

    // Typing after clicking a match row still edits the query instead of being swallowed.
    press(&mut app, KeyCode::Char(' '));
    press(&mut app, KeyCode::Char('f'));
    assert_eq!(app.transcript_search.search.query, "alpha f");
}

#[test]
fn revealing_manual_shell_and_question_keeps_them_open_instead_of_collapsing() {
    let shell = json!({
        "type": "effect",
        "id": "sh1",
        "generationStatus": "completed",
        "detail": {
            "kind": "shell",
            "toolName": "shell",
            "display": { "verb": "Ran", "message": "! echo hi", "suffix": "" }
        },
        "state": {
            "status": "completed",
            "output": { "stdout": "needle-shell-output" }
        }
    });
    let question = json!({
        "type": "effect",
        "id": "q1",
        "generationStatus": "completed",
        "detail": {
            "kind": "user_question",
            "toolName": "ask_user_question",
            "input": { "questions": [{ "question": "Pick one", "header": "Choice", "options": [] }] },
            "display": { "verb": "Asked", "message": "Pick one", "suffix": "" }
        },
        "state": {
            "status": "completed",
            "output": { "answers": [{ "question": "Pick one", "answer": "needle-question-answer" }] }
        }
    });
    let mut app = conversation(vec![shell, question], false);
    // Both entries open unfolded by default (`is_open == true` when absent from `expanded`).
    assert!(app
        .view
        .transcript
        .entry(0)
        .unwrap()
        .is_open(&app.view.expanded));
    assert!(app
        .view
        .transcript
        .entry(1)
        .unwrap()
        .is_open(&app.view.expanded));

    // Manually fold the shell entry (inserting its id flips `is_open` to false).
    app.view.expanded.insert("sh1".into());
    assert!(!app
        .view
        .transcript
        .entry(0)
        .unwrap()
        .is_open(&app.view.expanded));

    // Searching reveals the question body (keeping it open) and stepping to shell body unfolds it too.
    transcript_search::command(&mut app, "needle");
    assert!(app.transcript_search.hits.len() >= 2);
    assert!(app.transcript_search.hits.last().unwrap().in_body);
    assert!(app
        .view
        .transcript
        .entry(1)
        .unwrap()
        .is_open(&app.view.expanded));
    while transcript_search::current_hit(&app).is_some_and(|h| h.entry_id.as_ref() != "sh1") {
        press(&mut app, KeyCode::Up);
    }
    assert!(app
        .view
        .transcript
        .entry(0)
        .unwrap()
        .is_open(&app.view.expanded));
}

#[test]
fn indexes_file_edit_diffs_and_skips_non_rendered_server_notices() {
    let file_edit = json!({
        "type": "effect",
        "id": "fe1",
        "generationStatus": "completed",
        "detail": {
            "kind": "file_edit",
            "toolName": "edit",
            "display": { "verb": "Edited", "message": "src/lib.rs", "suffix": "" }
        },
        "state": {
            "status": "completed",
            "output": {
                "file": "src/lib.rs",
                "oldString": "let old_val = 1;",
                "newString": "let magic_diff_token = 2;"
            }
        }
    });
    let invisible_notice = json!({
        "type": "notice",
        "id": "n1",
        "level": "info",
        "message": "ghost-title-update",
        "detail": { "kind": "session_title_updated" }
    });
    let app = conversation(vec![file_edit, invisible_notice], false);

    let (_, edit_hits) =
        transcript_search::index::search(&app.view.transcript, "magic_diff_token", false);
    assert_eq!(edit_hits.len(), 1);
    assert_eq!(edit_hits[0].entry_id.as_ref(), "fe1");
    assert!(edit_hits[0].in_body);

    let (_, ghost_hits) =
        transcript_search::index::search(&app.view.transcript, "ghost-title-update", false);
    assert!(ghost_hits.is_empty());
}

#[test]
fn narrow_terminal_clips_status_message_inside_right_border() {
    let mut app = conversation(vec![message("u1", "user", "hello world")], false);
    transcript_search::command(&mut app, "");
    press(&mut app, KeyCode::Char('a'));
    let buf = render(30, 16, |f| vibe_rs::ui::draw(&mut app, f));
    let lines = rows(&buf);
    let top = lines.iter().position(|r| r.contains("┌─ Search")).unwrap();
    let bottom = lines.iter().position(|r| r.starts_with('└')).unwrap();
    for line in &lines[top + 1..bottom] {
        assert!(line.ends_with('│'), "right border overwritten in: {line:?}");
    }
}

#[test]
fn wrapped_match_highlights_across_rows_and_skips_group_headers() {
    let entries = vec![message(
        "u1",
        "user",
        "padding words before wrapped phrase target token at line break",
    )];
    let mut app = conversation(entries, false);
    transcript_search::command(&mut app, "phrase target");
    // Render narrow enough that "phrase target" wraps across two rows.
    let buf = render(32, 20, |f| vibe_rs::ui::draw(&mut app, f));
    let mut highlighted = String::new();
    for y in 0..buf.area.height {
        for x in 0..buf.area.width {
            let cell = &buf[(x, y)];
            if cell.modifier.contains(Modifier::REVERSED) && cell.modifier.contains(Modifier::BOLD)
            {
                highlighted.push_str(cell.symbol());
            }
        }
    }
    assert!(
        highlighted.contains("phrase") && highlighted.contains("target"),
        "expected wrapped match highlighted across rows, got: {highlighted:?}"
    );

    // Searching "ran" in a `worked_turn` highlights the tool call row, never the "Ran 2 commands" header.
    let mut worked = conversation(worked_turn(), false);
    transcript_search::command(&mut worked, "ran");
    let buf = render(100, 30, |f| vibe_rs::ui::draw(&mut worked, f));
    for (y, line) in rows(&buf).iter().enumerate() {
        if line.contains("Ran 2 commands") || line.contains("Worked for") {
            let has_reversed = (0..buf.area.width).any(|x| {
                buf[(x, y as u16)]
                    .modifier
                    .contains(Modifier::REVERSED | Modifier::BOLD)
            });
            assert!(
                !has_reversed,
                "group header must not be highlighted: {line:?}"
            );
        }
    }
}
