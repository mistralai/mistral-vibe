use serde_json::json;

use super::sticky;
use crate::server::MessageEntry;
use crate::transcript::FiredLoop;
use crate::ui::theme;

fn prompt(text: &str) -> MessageEntry {
    serde_json::from_value(json!({"role": "user", "content": [{"type": "text", "text": text}]}))
        .expect("a user message")
}

fn text_rows(lines: crate::ui::markdown::LinkedLines) -> Vec<String> {
    lines
        .lines()
        .iter()
        .map(|line| line.to_string().trim_end().to_owned())
        .collect()
}

fn rows(text: &str, width: u16) -> Vec<String> {
    text_rows(sticky(&prompt(text), None, None, width))
}

#[test]
fn a_one_line_prompt_keeps_its_row_then_the_separator() {
    assert_eq!(rows("one", 12), ["> one", &"─".repeat(12)]);
}

#[test]
fn a_multiline_prompt_is_cut_on_its_first_row_with_an_ellipsis() {
    assert_eq!(rows("one\ntwo\nthree", 12), ["> one…", &"─".repeat(12)]);
}

#[test]
fn a_long_single_line_ellipsizes_within_the_width() {
    let lines = rows(&"word ".repeat(400), 22);
    assert_eq!(lines.len(), 2);
    assert!(lines[0].ends_with('…'), "{lines:?}");
    assert!(
        lines.iter().all(|line| line.chars().count() <= 22),
        "{lines:?}"
    );
}

fn fired() -> FiredLoop {
    FiredLoop {
        loop_id: "ae1aa08a".into(),
        fired_at: None,
    }
}

fn loop_rows(text: &str, width: u16) -> Vec<String> {
    text_rows(sticky(&prompt(text), Some(&fired()), None, width))
}

#[test]
fn a_loop_prompt_pins_as_its_folded_title_in_the_primary_marker_colour() {
    let lines = sticky(
        &prompt("Say hi\nSay hi to the user."),
        Some(&fired()),
        None,
        30,
    );
    assert_eq!(lines.lines()[0].spans[0].style.fg, Some(theme::primary()));
    assert_eq!(
        loop_rows("Say hi\nSay hi to the user.", 30),
        ["⏵ Say hi", &"─".repeat(30)]
    );
    let lines = sticky(&prompt("tick"), None, None, 20);
    assert_eq!(lines.lines()[0].spans[0].style.fg, Some(theme::ORANGE));
}

#[test]
fn a_long_loop_title_is_cut_on_its_first_row() {
    let title = "word ".repeat(40);
    let lines = loop_rows(&format!("{title}\nthe instructions"), 22);
    assert_eq!(lines.len(), 2, "{lines:?}");
    assert!(lines[0].starts_with("⏵ word"), "{lines:?}");
    assert!(lines[0].ends_with('…'), "{lines:?}");
    assert!(lines[0].chars().count() <= 22, "{lines:?}");
    assert!(
        lines
            .iter()
            .all(|line| !line.contains("instructions") && !line.contains("loop")),
        "{lines:?}"
    );
}

#[test]
fn a_cut_inside_zero_width_marks_still_shows_the_ellipsis() {
    let lines = rows(&format!("{}\nnext", "e\u{301}".repeat(400)), 12);
    assert!(lines[0].ends_with('…'), "{lines:?}");
    assert!(lines.iter().all(|line| !line.contains("next")), "{lines:?}");
}

#[test]
fn under_a_steer_the_prompt_and_the_steer_take_one_row_each() {
    let lines = text_rows(sticky(
        &prompt("one\ntwo\nthree"),
        None,
        Some(&prompt("also check the docs and the changelog")),
        20,
    ));
    assert_eq!(lines, ["> one…", "↳ also check the…", &"─".repeat(20)]);
}
