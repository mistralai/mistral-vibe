//! Conversation search: background-ready index, Unicode normalization, temporary unfolding, Codex-style Enter/Esc, keys, `/find`, and short-terminal height caps.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::focus::Focus;
use vibe_rs::rail::Item;
use vibe_rs::transcript_search::{self, Source};
use vibe_rs::ui::transcript_search::max_window_height;

use crate::session_nav_support::{conversation, navigate, worked_turn};
use crate::support::{ctrl, message, press, redraw, send_key};

fn tool_entry(id: &str, verb: &str, msg: &str, output: &str) -> serde_json::Value {
    json!({
        "type": "effect",
        "id": id,
        "generationStatus": "completed",
        "detail": {
            "kind": "tool_call",
            "toolName": "bash",
            "display": { "verb": verb, "message": msg, "suffix": "" }
        },
        "state": {
            "status": "completed",
            "outputText": output,
            "display": {
                "verb": verb,
                "message": msg,
                "suffix": "",
                "success": true,
                "body": [{ "lead": "", "text": output }]
            }
        }
    })
}

#[test]
fn search_indexes_messages_and_tools_oldest_first_and_selects_latest() {
    let entries = vec![
        message("u1", "user", "Check the Alpha service"),
        tool_entry("e1", "Ran", "alpha-check", "status: ALPHA ok"),
        message("a1", "assistant", "The **alpha** service is healthy."),
    ];
    let mut app = conversation(entries, false);
    let (index, hits) = transcript_search::index::search(&app.view.transcript, "alpha", false);
    assert_eq!(hits.len(), 4);
    assert_eq!(hits[0].entry_id.as_ref(), "u1");
    assert_eq!(hits[0].source, Source::User);
    assert_eq!(hits[1].entry_id.as_ref(), "e1");
    assert!(!hits[1].in_body);
    assert_eq!(hits[2].entry_id.as_ref(), "e1");
    assert_eq!(hits[2].source, Source::Tool);
    assert!(hits[2].in_body);
    assert_eq!(hits[3].entry_id.as_ref(), "a1");
    assert_eq!(hits[3].source, Source::Assistant);
    assert!(!hits[3].in_body);
    for hit in &hits {
        let (snippet, start, end) = index.snippet(hit);
        assert!(snippet[start..end].eq_ignore_ascii_case("alpha"));
    }

    // Opening search defaults selection to the last (most recent) match.
    transcript_search::command(&mut app, "alpha");
    assert_eq!(app.transcript_search.list.selected(), 3);
    assert_eq!(
        transcript_search::current_hit(&app).map(|h| h.entry_id.as_ref()),
        Some("a1")
    );
}

#[test]
fn search_normalizes_accents_combining_marks_ligatures_and_typography_without_fuzzy() {
    let nfd_cafe = "Cafe\u{0301}";
    let entries = vec![
        message(
            "u1",
            "user",
            &format!(
                "Vérifier {nfd_cafe} au cœur — l\u{2019}erreur\u{00A0}: \u{201C}Straße\u{201D} ﬁle"
            ),
        ),
        message("a1", "assistant", "L'ÉCOLE à côté de Łódź et Søren"),
    ];
    let app = conversation(entries, false);
    let find = |q: &str| transcript_search::index::search(&app.view.transcript, q, false);

    // Accents (NFC and NFD combining marks) and accented uppercase.
    let (index, cafe_hits) = find("cafe");
    assert_eq!(cafe_hits.len(), 1);
    let (snippet, start, end) = index.snippet(&cafe_hits[0]);
    assert_eq!(&snippet[start..end], nfd_cafe);
    assert_eq!(find("café").1.len(), 1);
    assert_eq!(find("verifier").1.len(), 1);
    assert_eq!(find("ecole a cote").1.len(), 1);

    // Ligatures and non-decomposing Latin letters.
    let (index, coeur_hits) = find("coeur");
    assert_eq!(coeur_hits.len(), 1);
    let (snippet, start, end) = index.snippet(&coeur_hits[0]);
    assert_eq!(&snippet[start..end], "cœur");
    assert_eq!(find("strasse").1.len(), 1);
    assert_eq!(find("file").1.len(), 1);
    assert_eq!(find("lodz").1.len(), 1);
    assert_eq!(find("soren").1.len(), 1);

    // Typographic quotes, dashes and non-breaking spaces.
    assert_eq!(find("l'erreur :").1.len(), 1);
    assert_eq!(find("\"strasse\"").1.len(), 1);
    assert_eq!(find("- l'erreur").1.len(), 1);

    // Exact normalized substring only: must NOT perform fuzzy matching.
    assert!(find("vrf").1.is_empty());
    assert!(find("ecl").1.is_empty());
    assert!(find("cr").1.is_empty());
}

#[test]
fn search_waits_for_two_characters_before_matching() {
    let entries = vec![message("u1", "user", "alpha beta")];
    let mut app = conversation(entries, false);
    transcript_search::command(&mut app, "");
    press(&mut app, KeyCode::Char('a'));
    assert!(
        app.transcript_search.hits.is_empty(),
        "single character does not trigger search"
    );
    assert!(transcript_search::active_query(&app).is_none());

    press(&mut app, KeyCode::Char('l'));
    assert_eq!(app.transcript_search.hits.len(), 1);
    assert_eq!(transcript_search::active_query(&app), Some("al"));
}

#[test]
fn ctrl_x_slash_opens_search_including_shifted_slash_for_azerty() {
    let mut app = conversation(worked_turn(), true);
    navigate(&mut app);
    let shifted_slash = KeyEvent::new(KeyCode::Char('/'), KeyModifiers::SHIFT);
    send_key(&mut app, shifted_slash);
    assert_eq!(app.focus(), Focus::RailWindow);
    assert!(transcript_search::is_open(&app));
    assert!(transcript_search::typing(&app));
}

#[test]
fn enter_keeps_unfolded_match_while_esc_cancels_and_restores_view() {
    let entries = vec![
        message("u1", "user", "turn one"),
        tool_entry("e1", "Ran", "cmd1", "shared-needle-one"),
        message("a1", "assistant", "done one"),
        message("u2", "user", "turn two"),
        tool_entry("e2", "Ran", "cmd2", "shared-needle-two"),
        message("a2", "assistant", "done two"),
    ];
    let mut app = conversation(entries, true);
    app.view.scroll = 4;
    app.view.scroll_target = 4;
    assert!(!app.view.expanded.contains("turn-details:u1"));
    assert!(!app.view.expanded.contains("turn-details:u2"));

    // Defaults to the latest match (turn two): only turn two is temporarily unfolded.
    transcript_search::command(&mut app, "shared-needle");
    assert_eq!(app.transcript_search.hits.len(), 2);
    assert!(app.view.expanded.contains("turn-details:u2"));
    assert!(app.view.expanded.contains("e2"));
    assert!(!app.view.expanded.contains("turn-details:u1"));

    // Stepping up to turn one temporarily unfolds turn one and refolds turn two.
    press(&mut app, KeyCode::Up);
    assert!(app.view.expanded.contains("turn-details:u1"));
    assert!(app.view.expanded.contains("e1"));
    assert!(!app.view.expanded.contains("turn-details:u2"));
    assert!(!app.view.expanded.contains("e2"));

    // Esc cancels and restores original scroll offset and folds in a single keypress.
    press(&mut app, KeyCode::Esc);
    assert!(!transcript_search::is_open(&app));
    assert_eq!(app.view.scroll, 4);
    assert_eq!(app.view.scroll_target, 4);
    assert!(!app.view.expanded.contains("turn-details:u1"));
    assert!(!app.view.expanded.contains("e1"));

    // Reopen and accept with Enter: keeps the unfolded match and pending scroll.
    transcript_search::command(&mut app, "shared-needle");
    assert!(app.view.expanded.contains("turn-details:u2"));
    press(&mut app, KeyCode::Enter);
    assert!(!transcript_search::is_open(&app));
    assert!(app.view.expanded.contains("turn-details:u2"));
    assert!(app.view.expanded.contains("e2"));
    assert!(app.transcript_search.pending_scroll.is_some());
}

#[test]
fn find_on_empty_conversation_refuses_with_notice() {
    let mut app = App::default();
    transcript_search::command(&mut app, "anything");
    assert!(!transcript_search::is_open(&app));
    assert!(app.overlays.notice.is_some());
}

#[test]
fn ctrl_p_and_ctrl_n_step_matches_while_typing() {
    let entries = vec![
        message("u1", "user", "first target"),
        message("a1", "assistant", "second target"),
    ];
    let mut app = conversation(entries, false);
    transcript_search::command(&mut app, "target");
    assert_eq!(app.transcript_search.list.selected(), 1);

    send_key(&mut app, ctrl('p'));
    assert_eq!(app.transcript_search.list.selected(), 0);

    send_key(&mut app, ctrl('n'));
    assert_eq!(app.transcript_search.list.selected(), 1);
}

#[test]
fn ctrl_f_expands_and_collapses_even_when_search_field_is_focused() {
    let mut app = conversation(vec![message("u1", "user", "hello")], false);
    transcript_search::command(&mut app, "hello");
    assert!(transcript_search::typing(&app));
    assert!(!app.rail.expanded);

    send_key(&mut app, ctrl('f'));
    assert!(
        app.rail.expanded,
        "Ctrl+F expands even while search field is focused"
    );

    send_key(&mut app, ctrl('f'));
    assert!(!app.rail.expanded, "Ctrl+F collapses back while focused");
}

#[test]
fn short_terminal_window_height_preserves_transcript_space() {
    for screen_height in [12u16, 15, 20, 24, 30, 40] {
        let win = max_window_height(screen_height);
        assert!(win >= 3, "fits borders + input row at {screen_height}");
        assert!(win <= 10, "capped on tall screens at {screen_height}");
        let transcript_rows = screen_height.saturating_sub(win + 3);
        assert!(
            transcript_rows >= 5,
            "keeps at least 5 transcript rows at {screen_height} (got {transcript_rows})"
        );
    }
    assert_eq!(max_window_height(15), 3);
    assert_eq!(max_window_height(20), 5);
}

#[test]
fn rail_anchors_search_chip_last_when_transcript_is_non_empty() {
    let empty = App::default();
    assert!(!vibe_rs::rail::items(&empty).contains(&Item::Search));

    let mut app = conversation(vec![message("u1", "user", "hi")], false);
    app.todo_tracker
        .record(vec![vibe_rs::todo_tracker::TodoItem {
            id: "1".into(),
            content: "ship".into(),
            status: vibe_rs::todo_tracker::TodoStatus::InProgress,
        }]);
    redraw(&mut app);
    let items = vibe_rs::rail::items(&app);
    assert_eq!(items, vec![Item::Plan, Item::Search]);
    assert!(vibe_rs::rail::has_status_items(&app));
}

#[test]
fn ctrl_slash_opens_and_cancels_search() {
    let mut app = conversation(vec![message("u1", "user", "needle")], false);
    redraw(&mut app);

    // Direct Ctrl+/ opens and focuses search.
    send_key(&mut app, ctrl('/'));
    assert!(transcript_search::is_open(&app));
    assert!(transcript_search::typing(&app));

    // Ctrl+/ again cancels and closes it.
    send_key(&mut app, ctrl('/'));
    assert!(!transcript_search::is_open(&app));

    // AZERTY Ctrl+Shift+: under Kitty DISAMBIGUATE_ESCAPE_CODES (CSI 58;6u) opens it.
    send_key(
        &mut app,
        KeyEvent::new(
            KeyCode::Char(':'),
            KeyModifiers::CONTROL | KeyModifiers::SHIFT,
        ),
    );
    assert!(transcript_search::is_open(&app));

    // Legacy 0x1f (Ctrl+'7') and QWERTZ/Nordic Ctrl+Shift+7 also toggle it.
    send_key(&mut app, ctrl('7'));
    assert!(!transcript_search::is_open(&app));
    send_key(
        &mut app,
        KeyEvent::new(
            KeyCode::Char('7'),
            KeyModifiers::CONTROL | KeyModifiers::SHIFT,
        ),
    );
    assert!(transcript_search::is_open(&app));
    send_key(
        &mut app,
        KeyEvent::new(
            KeyCode::Char('/'),
            KeyModifiers::CONTROL | KeyModifiers::SHIFT,
        ),
    );
    assert!(!transcript_search::is_open(&app));
}

#[test]
fn reopening_search_keeps_previous_query_selected_for_immediate_overwrite() {
    let entries = vec![
        message("u1", "user", "alpha one"),
        message("a1", "assistant", "alpha two and beta"),
    ];
    let mut app = conversation(entries, false);
    transcript_search::command(&mut app, "alpha");
    assert_eq!(app.transcript_search.hits.len(), 2);
    assert_eq!(app.transcript_search.list.selected(), 1);
    press(&mut app, KeyCode::Enter);
    assert!(!transcript_search::is_open(&app));

    // Reopening with Ctrl+/ (or `/find` alone) keeps "alpha" fully selected.
    send_key(&mut app, ctrl('/'));
    assert!(transcript_search::is_open(&app));
    assert_eq!(app.transcript_search.search.query, "alpha");
    assert_eq!(app.transcript_search.search.anchor, Some(0));
    assert_eq!(app.transcript_search.search.cursor, "alpha".len());
    assert_eq!(app.transcript_search.hits.len(), 2);

    // Stepping Up immediately continues navigating the retained search.
    press(&mut app, KeyCode::Up);
    assert_eq!(app.transcript_search.list.selected(), 0);

    // Typing a new character replaces the whole selected query immediately.
    press(&mut app, KeyCode::Char('b'));
    assert_eq!(app.transcript_search.search.query, "b");
    assert_eq!(app.transcript_search.search.anchor, None);
    press(&mut app, KeyCode::Char('e'));
    assert_eq!(app.transcript_search.search.query, "be");
    assert_eq!(app.transcript_search.hits.len(), 1);
}
