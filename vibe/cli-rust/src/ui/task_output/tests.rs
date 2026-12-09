//! Search highlights in a task's output, across the wraps of one line but never across two lines, the current match marked.

use ratatui::style::{Modifier, Style};

use super::{lit, Found, Styles};
use crate::tasks_panel::find::Hit;
use crate::tasks_panel::Row;

const HIT: Style = Style::new().add_modifier(Modifier::BOLD);
const CURRENT: Style = Style::new().add_modifier(Modifier::REVERSED);

/// The lit parts of each `(row, origin)`, for a query `length` bytes long.
fn lit_parts(
    rows: &[(&str, (usize, usize))],
    hits: &[Hit],
    length: usize,
    current: Option<Hit>,
) -> Vec<(String, Style)> {
    let styles = Styles {
        text: Style::new(),
        hit: HIT,
        current: CURRENT,
    };
    let found = Found {
        hits,
        length,
        current,
    };
    rows.iter()
        .flat_map(|(text, (line, start))| {
            let row = Row {
                line: *line,
                range: *start..start + text.len(),
            };
            lit(text, &row, &found, styles).spans
        })
        .filter(|span| span.style != Style::new())
        .map(|span| (span.content.into_owned(), span.style))
        .collect()
}

#[test]
fn lights_a_match_split_by_a_wrap_on_both_rows() {
    let parts = lit_parts(&[("abcde", (0, 0)), ("fgh", (0, 5))], &[(0, 3)], 3, None);
    assert_eq!(parts, [("de".to_owned(), HIT), ("f".to_owned(), HIT)]);
}

#[test]
fn never_lights_the_next_line() {
    assert!(lit_parts(&[("fgh", (1, 0))], &[(0, 3)], 3, None).is_empty());
}

#[test]
fn marks_the_current_match() {
    let parts = lit_parts(
        &[("Error and ERROR", (0, 0))],
        &[(0, 0), (0, 10)],
        5,
        Some((0, 10)),
    );
    assert_eq!(
        parts,
        [("Error".to_owned(), HIT), ("ERROR".to_owned(), CURRENT)]
    );
}

#[test]
fn marks_a_split_current_match_on_both_rows() {
    let parts = lit_parts(
        &[("abcde", (0, 0)), ("fgh", (0, 5))],
        &[(0, 3)],
        3,
        Some((0, 3)),
    );
    assert_eq!(
        parts,
        [("de".to_owned(), CURRENT), ("f".to_owned(), CURRENT)]
    );
}

#[test]
fn a_command_the_title_fits_adds_no_rows() {
    assert!(super::command_rows("cargo test", true, 60, 5).is_empty());
}

#[test]
fn a_command_the_title_cuts_shows_whole_and_wrapped() {
    let command = "uv run python watch_pdfs.py --source invoices/ --report reports/full-index.json";
    let rows = super::command_rows(command, true, 40, 5);
    assert!(rows.len() > 1);
    assert!(rows.iter().all(|row| row.chars().count() <= 38));
    assert_eq!(rows.join(" "), format!("$ {command}"));
}

#[test]
fn a_multi_line_command_shows_each_line() {
    let rows = super::command_rows("cat <<EOF\nhello\nEOF", false, 60, 5);
    assert_eq!(rows, ["$ cat <<EOF", "hello", "EOF"]);
}

#[test]
fn rows_past_the_cap_end_in_an_ellipsis() {
    let command = "a ".repeat(100);
    let rows = super::command_rows(&command, true, 20, 2);
    assert_eq!(rows.len(), 2);
    assert!(rows[1].ends_with('…'));
}

/// An 80×24 screen showing a running task's output window, for `command` and `output`.
fn output_screen(command: &str, output: &str) -> String {
    let mut app = crate::app::App::default();
    let task = serde_json::json!({ "processId": "p", "command": command, "status": "running" });
    app.session.background_tasks = vec![serde_json::from_value(task).unwrap()];
    app.rail.window = Some(crate::rail::Item::Tasks);
    let client = std::sync::Arc::new(crate::server::Client::stub());
    assert!(crate::tasks_panel::show_output(&mut app, &client));
    app.tasks_panel
        .shown_mut()
        .unwrap()
        .append(output.as_bytes());
    let mut terminal = ratatui::Terminal::new(ratatui::backend::TestBackend::new(80, 24)).unwrap();
    terminal.draw(|frame| app.draw(frame)).unwrap();
    let buffer = terminal.backend().buffer();
    (0..buffer.area.height)
        .map(|y| {
            (0..buffer.area.width)
                .map(|x| buffer[(x, y)].symbol())
                .collect::<String>()
        })
        .collect::<Vec<_>>()
        .join("\n")
}

/// A command that wraps to eleven rows at 80 columns, taller than half the usual window.
fn tall_command() -> String {
    format!(
        "uv run python watch_pdfs.py {}--report reports/full-index.json",
        "--source invoices/ ".repeat(40)
    )
}

#[test]
fn a_long_command_above_short_output_shows_whole() {
    let screen = output_screen(&tall_command(), "done\n");
    assert!(screen.contains("reports/full-index.json"), "{screen}");
    assert!(screen.contains("done"), "{screen}");
}

#[test]
fn a_tall_command_above_long_output_shows_whole() {
    let output: String = (1..=40).map(|index| format!("line {index}\n")).collect();
    let screen = output_screen(&tall_command(), &output);
    assert!(screen.contains("reports/full-index.json"), "{screen}");
    assert!(screen.contains("line 40"), "{screen}");
}
