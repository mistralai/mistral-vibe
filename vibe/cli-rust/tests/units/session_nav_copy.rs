//! Navigation mode on the conversation: what `c` and `m` copy, the cursor's mark, and which clicks keep the mode.

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::focus::Focus;
use vibe_rs::session_nav::{self, Kind};

use crate::session_nav_support::{conversation, cursor, navigate, worked_turn};
use crate::support::{message, press, redraw, row};

#[test]
fn c_copies_an_agent_message_as_shown_and_m_its_markdown() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    let item = session_nav::current(&app)
        .cloned()
        .expect("the newest item");
    let (transcript, _) = vibe_rs::subagents::active_transcript(&app);
    assert_eq!(
        session_nav::text::shown(transcript, &item).as_deref(),
        Some("Done\n\nIt works.")
    );
    assert_eq!(
        session_nav::text::source(transcript, &item).as_deref(),
        Some("# Done\n\nIt **works**.")
    );
}

#[test]
fn c_on_a_tool_call_copies_its_output() {
    let mut history = worked_turn();
    history.truncate(4);
    history.push(message("a2", "assistant", "Done."));
    let mut app = conversation(history, false);
    session_nav::toggle(&mut app, "tool-group:t1");
    navigate(&mut app);
    let tool = app
        .session_nav
        .items
        .iter()
        .find(|item| item.key == "t2")
        .cloned()
        .expect("the open group lists its calls");
    assert_eq!(tool.kind, Kind::Tool);
    assert_eq!(tool.parent.as_deref(), Some("tool-group:t1"));
    let (transcript, _) = vibe_rs::subagents::active_transcript(&app);
    let text = session_nav::text::shown(transcript, &tool).unwrap_or_default();
    assert!(text.contains("b.txt"), "{text:?}");
}

#[test]
fn only_a_click_on_the_prompt_text_leaves_navigation_mode() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    let area = app.view.input_area;
    crate::support::click(&mut app, 10, 3);
    crate::support::click(&mut app, 2, area.y);
    crate::support::click(&mut app, 2, area.bottom() - 1);
    redraw(&mut app);
    assert!(
        session_nav::active(&app),
        "the conversation, the title and the hint row keep the mode"
    );
    crate::support::click(&mut app, 4, area.y + 1);
    assert_eq!(
        app.focus(),
        Focus::Composer,
        "the prompt's text takes the keyboard back"
    );

    navigate(&mut app);
    let model = app.view.model_area;
    crate::support::click(&mut app, model.x, model.y);
    assert!(app.model_picker.open, "the model name still opens /model");
}

#[test]
fn c_copies_a_settled_status_and_an_interrupt() {
    let fork = json!({
        "id": "fork", "type": "checkpoint", "kind": "rewind_fork", "local": true,
        "message": "Forked to a new session.\nsession: 5004d667 (before rewind) → 1928a6aa (after rewind)",
    });
    let moved = json!({
        "id": "moved", "type": "checkpoint", "kind": "relocation",
        "details": {"cwd": "/srv/b", "previousCwd": "/srv/a"},
    });
    let stop = json!({"id": "stop", "type": "interrupt"});
    let mut app = conversation(vec![message("u1", "user", "go"), fork, moved, stop], false);
    navigate(&mut app);
    let (transcript, _) = vibe_rs::subagents::active_transcript(&app);
    let text = |key: &str| {
        let item = app.session_nav.items.iter().find(|item| item.key == key)?;
        session_nav::text::shown(transcript, item)
    };
    assert_eq!(
        text("fork").as_deref(),
        Some(
            "Forked to a new session.\nsession: 5004d667 (before rewind) → 1928a6aa (after rewind)"
        )
    );
    assert_eq!(
        text("moved").as_deref(),
        Some("Moved from /srv/a to /srv/b")
    );
    assert_eq!(
        text("stop").as_deref(),
        Some("Interrupted · What should Vibe do instead?")
    );
}

#[test]
fn c_is_hinted_only_when_the_item_has_text_to_copy() {
    let started = json!({
        "id": "spawn", "type": "effect", "generationStatus": "completed",
        "detail": {"kind": "subagent", "toolName": "subagent.spawn",
            "input": {"task": "list"}, "childSessionId": "child",
            "display": {"verb": "Starting", "settledVerb": "Started", "settledMessage": "file-lister"}},
        "state": {"status": "completed"},
    });
    let mut app = conversation(vec![message("u1", "user", "delegate"), started], false);
    app.subagents.status_list_enabled = false;
    navigate(&mut app);
    assert_eq!(cursor(&app), Some(("spawn".into(), Kind::Subagent)));
    let keys = |app: &vibe_rs::app::App| {
        let hints = session_nav::hints(app).unwrap_or_default();
        hints.iter().map(|(key, _)| *key).collect::<Vec<_>>()
    };
    assert!(
        !keys(&app).contains(&"c"),
        "nothing to copy: {:?}",
        keys(&app)
    );
    press(&mut app, KeyCode::Up);
    assert!(keys(&app).contains(&"c"), "the prompt copies");
}

/// The rows of `buffer` whose column `x` carries the cursor's band (excluding the scrollbar gutter).
/// A user message's tinted band shifts the hover base, so both hover colors match.
pub(crate) fn banded(buffer: &ratatui::buffer::Buffer, x: u16) -> Vec<String> {
    let on_default = vibe_rs::ui::theme::user::nav_cursor_bg(vibe_rs::ui::theme::background());
    let on_user_band = vibe_rs::ui::theme::user::nav_cursor_bg(vibe_rs::ui::theme::user::band_bg());
    let width = buffer
        .area
        .width
        .saturating_sub(vibe_rs::ui::transcript::GUTTER);
    (0..buffer.area.height)
        .filter(|&y| {
            let bg = buffer[(x, y)].bg;
            bg == on_default || bg == on_user_band
        })
        .map(|y| {
            (0..width)
                .map(|col| buffer[(col, y)].symbol())
                .collect::<String>()
                .trim()
                .to_owned()
        })
        .collect()
}

#[test]
fn the_band_covers_a_whole_open_group_and_a_prompt_without_its_rule() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Right);
    let buffer = redraw(&mut app);
    let rows = banded(&buffer, 0);
    assert!(
        rows.first().is_some_and(|row| row.starts_with("⏷ Worked")),
        "{rows:?}"
    );
    assert!(
        rows.last()
            .is_some_and(|row| row.contains("Ran 2 commands")),
        "down to its last step: {rows:?}"
    );

    press(&mut app, KeyCode::Up);
    let buffer = redraw(&mut app);
    assert_eq!(
        banded(&buffer, 0),
        ["> fix it"],
        "the prompt's rule stays unmarked"
    );
}

#[test]
fn an_open_thought_sits_in_a_tool_border() {
    let thought = json!({"id": "r1", "type": "reasoning", "text": "one\ntwo", "generationStatus": "completed"});
    let mut app = conversation(
        vec![
            message("u1", "user", "go"),
            thought,
            message("a1", "assistant", "ok"),
        ],
        false,
    );
    app.view.transcript.set_show_reasoning(true);
    app.view.transcript_cache.invalidate_layout();
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Right);
    let buffer = redraw(&mut app);
    assert_eq!(banded(&buffer, 0), ["⏷ Thought", "│ one", "└ two"]);
}

#[test]
fn the_cursor_tints_its_whole_item_block_keeping_the_text_color() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    let buffer = redraw(&mut app);
    let base = vibe_rs::ui::theme::background();
    let band = vibe_rs::ui::theme::block_hover_bg(base);
    let rows: Vec<u16> = (0..buffer.area.height)
        .filter(|&y| buffer[(0, y)].bg == band)
        .collect();
    let text: Vec<String> = rows
        .iter()
        .map(|&y| row(&buffer, y).trim().to_owned())
        .collect();
    assert!(
        text.first().is_some_and(|row| row.starts_with("Done")),
        "{text:?}"
    );
    assert!(
        text.last().is_some_and(|row| row.starts_with("It works.")),
        "{text:?}"
    );
    // The transcript's content stops short of its two-column scrollbar gutter.
    let width = buffer.area.width - 2;
    for &y in &rows {
        assert!(
            (0..width).all(|x| buffer[(x, y)].bg == band),
            "row {y} is tinted edge to edge"
        );
    }
    let title = (0..width)
        .find(|&x| buffer[(x, rows[0])].symbol().trim() != "")
        .expect("the title paints");
    assert_ne!(
        buffer[(title, rows[0])].fg,
        vibe_rs::ui::theme::block_cursor_fg(),
        "the text keeps its own color"
    );

    press(&mut app, KeyCode::Up);
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    press(&mut app, KeyCode::Right);
    redraw(&mut app);
    press(&mut app, KeyCode::Down);
    let buffer = redraw(&mut app);
    let step = (0..buffer.area.height)
        .find(|&y| row(&buffer, y).contains("⏵ Ran 2 commands"))
        .expect("the nested tool group is painted");
    assert_eq!(
        buffer[(2, step)].bg,
        band,
        "a nested item's block starts at its chevron"
    );
    assert_eq!(buffer[(0, step)].bg, base, "past the group's guide");
}

#[test]
fn a_call_that_unfolds_with_no_text_offers_no_c() {
    let edit = json!({
        "id": "edit", "type": "effect", "generationStatus": "completed",
        "detail": {"kind": "file_edit", "toolName": "edit_file", "input": {"path": "a.txt"}},
        "state": {"status": "completed", "output": {}},
    });
    let mut app = conversation(vec![message("u1", "user", "edit"), edit], false);
    navigate(&mut app);
    redraw(&mut app);
    assert_eq!(cursor(&app).map(|c| c.0), Some("edit".into()));
    let item = session_nav::current(&app).cloned().expect("the call");
    let (transcript, _) = vibe_rs::subagents::active_transcript(&app);
    let copies = session_nav::text::shown(transcript, &item).is_some();
    let hints = session_nav::hints(&app).unwrap_or_default();
    assert_eq!(
        hints.iter().any(|(key, _)| *key == "c"),
        copies,
        "the hint offers `c` exactly when it copies: {hints:?}"
    );
}

#[test]
fn c_copies_a_rule_and_a_table_as_their_markdown_not_a_screen_of_fill() {
    let md = "Intro\n\n---\n\n| a | bb |\n|---|---|\n| 1 | 22 |\n| 3 | 44 |\n\nEnd";
    let mut app = conversation(
        vec![message("u1", "user", "go"), message("a1", "assistant", md)],
        true,
    );
    navigate(&mut app);
    let item = session_nav::current(&app).cloned().expect("the answer");
    let (transcript, _) = vibe_rs::subagents::active_transcript(&app);
    assert_eq!(
        session_nav::text::shown(transcript, &item).as_deref(),
        Some("Intro\n\n---\n\n| a | bb |\n|---|---|\n| 1 | 22 |\n| 3 | 44 |\n\nEnd")
    );
}

#[test]
fn c_copies_a_prompt_s_local_echo_as_typed() {
    let mut echo = message("u1", "user", "  keep **this** as typed");
    echo["local"] = json!(true);
    let mut app = conversation(vec![echo], true);
    navigate(&mut app);
    let item = session_nav::current(&app).cloned().expect("the echo");
    let (transcript, _) = vibe_rs::subagents::active_transcript(&app);
    assert_eq!(
        session_nav::text::shown(transcript, &item).as_deref(),
        Some("  keep **this** as typed")
    );
}
