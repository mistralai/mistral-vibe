use super::{push_checkpoint, push_command_error, push_command_status};
use crate::server::{CheckpointEntry, HistoryEntry};
use crate::transcript::grouping::renders_nothing;
use crate::ui::markdown::LinkedLines;
use crate::ui::theme;

fn texts(lines: &LinkedLines) -> Vec<String> {
    lines
        .lines()
        .iter()
        .map(|line| {
            line.spans
                .iter()
                .map(|span| span.content.as_ref())
                .collect()
        })
        .collect()
}

#[test]
fn a_status_row_marks_its_first_line_and_aligns_the_rest_under_it() {
    let mut lines = LinkedLines::default();
    let text = "Plugins reloaded.\n\n- `+` `review` 1.0.0\n- `-` `legacy`";
    push_command_status(&mut lines, text, 80, "✓", theme::status_ready());
    let rows = texts(&lines);
    assert!(rows[0].trim().is_empty(), "a gap opens the row");
    assert_eq!(rows[1], "✓ Plugins reloaded.");
    assert!(rows[2].starts_with("  • + review"), "{rows:?}");
    assert!(rows[3].starts_with("  • - legacy"), "{rows:?}");
    let marker = &lines.lines()[1].spans[0];
    assert_eq!(marker.style.fg, Some(theme::status_ready()));
}

#[test]
fn a_wrapped_status_line_hangs_under_the_text() {
    let mut lines = LinkedLines::default();
    push_command_status(&mut lines, &"word ".repeat(10), 20, "⚠", theme::warning());
    let rows = texts(&lines);
    assert!(rows[1].starts_with("⚠ word"));
    assert!(rows[2].starts_with("  word"), "{rows:?}");
    assert_eq!(lines.folds()[2].map(|fold| fold.hang), Some(2));
}

#[test]
fn an_error_row_is_sanitized_and_only_its_marker_is_colored() {
    let mut lines = LinkedLines::default();
    push_command_error(&mut lines, "\x1b[31mboom\x1b[0m\nsecond line", 80);
    let rows = texts(&lines);
    assert_eq!(rows[1], "✕ Error: boom");
    assert_eq!(rows[2], "  second line");
    let spans = &lines.lines()[1].spans;
    assert_eq!(spans[0].style.fg, Some(theme::error()));
    assert_eq!(spans[1].style.fg, Some(theme::foreground()));
}

fn resumed() -> CheckpointEntry {
    CheckpointEntry {
        generation_status: Some("completed".to_string()),
        kind: "resumed".to_string(),
        message: Some("Resumed after a restart".to_string()),
        details: serde_json::json!({}),
    }
}

#[test]
fn a_resumed_turn_paints_a_settled_row_from_the_server() {
    let mut lines = LinkedLines::default();
    push_checkpoint(&mut lines, &resumed(), 80, (false, false), false, 0);
    assert_eq!(texts(&lines)[1], "✓ Resumed after a restart");
    assert!(!renders_nothing(
        &HistoryEntry::Checkpoint(resumed()),
        false
    ));
}

fn summary() -> CheckpointEntry {
    CheckpointEntry {
        generation_status: Some("completed".to_string()),
        kind: "summary".to_string(),
        message: Some("Conversation summarized".to_string()),
        details: serde_json::json!({"entryId": "user-2", "summary": "Found the bug.\nFixed it."}),
    }
}

#[test]
fn a_summary_paints_a_folded_row_that_unfolds_its_summary() {
    let mut folded = LinkedLines::default();
    push_checkpoint(&mut folded, &summary(), 80, (false, false), false, 0);
    let mut unfolded = LinkedLines::default();
    push_checkpoint(&mut unfolded, &summary(), 80, (false, true), false, 0);

    assert_eq!(texts(&folded)[1..], ["⏵ Conversation summarized"]);
    assert_eq!(
        texts(&unfolded)[1..],
        [
            "⏷ Conversation summarized",
            "  Found the bug.",
            "  Fixed it."
        ]
    );
    assert!(!renders_nothing(
        &HistoryEntry::Checkpoint(summary()),
        false
    ));
}
