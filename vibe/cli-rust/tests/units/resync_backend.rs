//! The backend moves the cursor explicitly after multi-codepoint graphemes and emoji-prone
//! single codepoints, so terminal width drift stops there.

use std::num::NonZeroU16;

use ratatui::backend::{Backend, CrosstermBackend};
use ratatui::buffer::{Cell, CellDiffOption};
use ratatui::style::{Color, Modifier, Style};
use vibe_rs::resync_backend::ResyncBackend;

const SYNC_BEGIN: &str = "\x1b[?2026h";
const SYNC_END: &str = "\x1b[?2026l";

fn drawn(symbols: &[&'static str]) -> String {
    let cells: Vec<Cell> = symbols.iter().map(|symbol| Cell::new(symbol)).collect();
    drawn_cells(&cells)
}

fn drawn_cells(cells: &[Cell]) -> String {
    let mut out = Vec::new();
    let row = cells
        .iter()
        .enumerate()
        .map(|(x, cell)| (x as u16, 0, cell));
    ResyncBackend::with_truecolor(&mut out, true)
        .draw(row)
        .unwrap();
    String::from_utf8(out).unwrap()
}

#[test]
fn cell_after_a_cluster_is_drawn_at_its_own_column() {
    let out = drawn(&["a", "ណ្ដ", " ", "▇"]);
    assert!(out.contains("\x1b[1;3H ▇"), "{out:?}");
    assert_eq!(out.matches("\x1b[1;").count(), 2, "{out:?}");
}

#[test]
fn single_codepoint_cells_get_separate_moves() {
    let out = drawn(&["a", "▶", "⚠", "▇"]);
    // Moves before "a", after "▶" and after "⚠".
    assert_eq!(out.matches("\x1b[1;").count(), 3, "{out:?}");
}

#[test]
fn letters_and_borders_skip_the_move() {
    let out = drawn(&["─", "▇", "│", "é", "•", "ж", "λ", "ᠷ", "⠋", "·", "└", "b"]);
    assert_eq!(out.matches("\x1b[1;").count(), 1, "{out:?}");
}

#[test]
fn non_ascii_single_codepoint_gets_its_own_move() {
    // Flag emoji U+1F1FA: unicode-width says 1, terminals draw 2. Resync stops drift.
    let out = drawn(&["a", "🇺", "b", "▇"]);
    // Moves before "a" and after "🇺".
    assert_eq!(out.matches("\x1b[1;").count(), 2, "{out:?}");
}

#[test]
fn resync_does_not_reemit_styles() {
    let mut cell = Cell::new("⚠");
    cell.set_style(Style::new().fg(Color::Red).add_modifier(Modifier::BOLD));
    let out = drawn_cells(&[cell.clone(), cell.clone(), cell]);
    assert_eq!(out.matches("\x1b[1;").count(), 3, "{out:?}");
    assert_eq!(out.matches("\x1b[38;5;").count(), 1, "{out:?}");
    assert_eq!(out.matches("\x1b[1m").count(), 1, "{out:?}");
    assert_eq!(out.matches("\x1b[39m").count(), 1, "{out:?}");
}

#[test]
fn ascii_output_matches_crossterm_backend() {
    let styles = [
        Style::new().add_modifier(Modifier::BOLD | Modifier::DIM),
        Style::new().fg(Color::Red).add_modifier(Modifier::BOLD),
        Style::new()
            .bg(Color::Blue)
            .add_modifier(Modifier::REVERSED | Modifier::ITALIC),
        Style::new()
            .underline_color(Color::Green)
            .add_modifier(Modifier::UNDERLINED),
        Style::new().add_modifier(Modifier::SLOW_BLINK | Modifier::CROSSED_OUT),
        Style::new(),
    ];
    let cells: Vec<Cell> = styles
        .iter()
        .map(|style| {
            let mut cell = Cell::new("x");
            cell.set_style(*style);
            cell
        })
        .collect();
    let mut expected = Vec::new();
    let row = cells
        .iter()
        .enumerate()
        .map(|(x, cell)| (x as u16, 0, cell));
    CrosstermBackend::new(&mut expected).draw(row).unwrap();
    let expected = String::from_utf8(expected).unwrap();
    assert_eq!(
        drawn_cells(&cells),
        format!("{SYNC_BEGIN}{expected}{SYNC_END}")
    );
}

fn drawn_rgb(truecolor: bool) -> String {
    let mut cell = Cell::new("x");
    cell.set_style(
        Style::new()
            .fg(Color::Rgb(0xFF, 0x82, 0x05))
            .bg(Color::Rgb(0x12, 0x12, 0x12)),
    );
    let mut out = Vec::new();
    ResyncBackend::with_truecolor(&mut out, truecolor)
        .draw(std::iter::once((0, 0, &cell)))
        .unwrap();
    String::from_utf8(out).unwrap()
}

#[test]
fn truecolor_terminal_gets_rgb_sgr() {
    let out = drawn_rgb(true);
    assert!(out.contains("38;2;255;130;5"), "{out:?}");
    assert!(out.contains("48;2;18;18;18"), "{out:?}");
}

#[test]
fn terminal_without_truecolor_gets_the_256_color_palette() {
    // Terminal.app reads `38;2;255;130;5` as separate attributes: the trailing 5 blinks.
    let out = drawn_rgb(false);
    assert!(!out.contains(";2;"), "{out:?}");
    assert!(out.contains("38;5;208"), "{out:?}");
    assert!(out.contains("48;5;233"), "{out:?}");
}

#[test]
fn downgraded_cells_keep_underline_color_and_resync_moves() {
    let rgb = Color::Rgb(0xFF, 0x82, 0x05);
    let cells: Vec<Cell> = ["a", "ណ្ដ", " ", "▇"]
        .iter()
        .map(|symbol| {
            let mut cell = Cell::new(symbol);
            cell.set_style(
                Style::new()
                    .underline_color(rgb)
                    .add_modifier(Modifier::UNDERLINED),
            );
            cell
        })
        .collect();
    let mut out = Vec::new();
    let row = cells
        .iter()
        .enumerate()
        .map(|(x, cell)| (x as u16, 0, cell));
    ResyncBackend::with_truecolor(&mut out, false)
        .draw(row)
        .unwrap();
    let out = String::from_utf8(out).unwrap();
    assert!(out.contains("58;5;208"), "{out:?}");
    assert!(!out.contains(";2;"), "{out:?}");
    assert!(out.contains("\x1b[1;3H ▇"), "{out:?}");
}

#[test]
fn cluster_starting_with_ascii_gets_its_own_move() {
    let out = drawn(&["e\u{301}", "b"]);
    assert_eq!(out.matches("\x1b[1;").count(), 2, "{out:?}");
}

fn linked(url: &str, label: &str) -> Cell {
    let mut cell = Cell::default();
    cell.set_symbol(&format!("\x1b]8;;{url}\x07{label}\x1b]8;;\x07"));
    cell
}

#[test]
fn a_link_sends_its_destination_once_per_run() {
    let url = "https://docs.mistral.ai";
    let mut cells: Vec<Cell> = ["d", "o", "c", "s"]
        .iter()
        .map(|c| linked(url, c))
        .collect();
    cells.push(Cell::new(" "));
    let out = drawn_cells(&cells);
    assert!(
        out.contains(&format!("\x1b]8;;{url}\x07docs\x1b]8;;\x07 ")),
        "{out:?}"
    );
    assert_eq!(out.matches(url).count(), 1, "{out:?}");
}

#[test]
fn each_destination_opens_and_closes_once_across_skipped_cells() {
    let (a, b) = ("https://a.example", "https://b.example");
    let cells = [
        linked(a, "x"),
        linked(a, "y"),
        linked(a, "z"),
        linked(b, "w"),
        Cell::new(" "),
    ];
    let mut out = Vec::new();
    // The diff skipped columns 2-4, so the cursor moves inside the first link.
    let row = [0, 1, 5, 6, 7]
        .into_iter()
        .zip(&cells)
        .map(|(x, cell)| (x, 0, cell));
    ResyncBackend::with_truecolor(&mut out, true)
        .draw(row)
        .unwrap();
    let out = String::from_utf8(out).unwrap();
    assert!(
        out.contains(&format!("\x1b]8;;{a}\x07xy\x1b[1;6Hz\x1b]8;;\x07")),
        "{out:?}"
    );
    assert!(
        out.contains(&format!("\x1b]8;;{b}\x07w\x1b]8;;\x07 ")),
        "{out:?}"
    );
    assert_eq!(out.matches("\x1b]8;;\x07").count(), 2, "{out:?}");
}

const A: &str = "https://a.example";

/// Draws `(x, y, cell)` and checks every opened link is closed again.
fn drawn_at(cells: &[(u16, u16, Cell)], truecolor: bool) -> String {
    let mut out = Vec::new();
    let content = cells.iter().map(|(x, y, cell)| (*x, *y, cell));
    ResyncBackend::with_truecolor(&mut out, truecolor)
        .draw(content)
        .unwrap();
    let out = String::from_utf8(out).unwrap();
    let closes = out.matches("\x1b]8;;\x07").count();
    assert_eq!(out.matches("\x1b]8;;").count(), 2 * closes, "{out:?}");
    out
}

#[test]
fn a_plain_cell_between_two_links_closes_and_reopens() {
    let cells = [
        (0, 0, linked(A, "x")),
        (1, 0, Cell::new(" ")),
        (2, 0, linked(A, "y")),
    ];
    let out = drawn_at(&cells, true);
    assert!(
        out.contains(&format!(
            "\x1b]8;;{A}\x07x\x1b]8;;\x07 \x1b]8;;{A}\x07y\x1b]8;;\x07"
        )),
        "{out:?}"
    );
}

#[test]
fn a_lone_linked_cell_keeps_its_own_open_and_close() {
    let out = drawn_at(&[(0, 0, linked(A, "x"))], true);
    assert!(
        out.contains(&format!("\x1b]8;;{A}\x07x\x1b]8;;\x07")),
        "{out:?}"
    );
}

#[test]
fn a_run_wrapping_to_the_next_row_opens_once() {
    let cells = [(9, 0, linked(A, "x")), (0, 1, linked(A, "y"))];
    let out = drawn_at(&cells, true);
    assert!(
        out.contains(&format!("\x1b]8;;{A}\x07x\x1b[2;1Hy\x1b]8;;\x07")),
        "{out:?}"
    );
}

#[test]
fn a_wide_cell_inside_a_run_keeps_its_forced_width() {
    let mut wide = linked(A, "中");
    wide.set_diff_option(CellDiffOption::ForcedWidth(NonZeroU16::new(2).unwrap()));
    let cells = [(0, 0, linked(A, "x")), (1, 0, wide), (3, 0, linked(A, "y"))];
    let out = drawn_at(&cells, true);
    assert!(
        out.contains(&format!("\x1b]8;;{A}\x07x中\x1b[1;4Hy\x1b]8;;\x07")),
        "{out:?}"
    );
}

#[test]
fn downgraded_cells_still_open_a_link_once() {
    let mut cells = [(0, 0, linked(A, "x")), (1, 0, linked(A, "y"))];
    for (_, _, cell) in &mut cells {
        cell.set_style(Style::new().fg(Color::Rgb(0xFF, 0x82, 0x05)));
    }
    let out = drawn_at(&cells, false);
    assert!(out.contains("38;5;"), "{out:?}");
    assert!(
        out.contains(&format!("\x1b]8;;{A}\x07xy\x1b]8;;\x07")),
        "{out:?}"
    );
}
