//! Soft-wrapped rows copy as the line they display, not as the rows they paint.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::style::Style;

use vibe_rs::selection::fold::{self, Fold, Folds};
use vibe_rs::ui::markdown::command_result_linked;

fn buffer(rows: &[&str]) -> Buffer {
    let mut buf = Buffer::empty(Rect::new(0, 0, 12, rows.len() as u16));
    for (y, row) in rows.iter().enumerate() {
        buf.set_string(0, y as u16, row, Style::default());
    }
    buf
}

#[test]
fn gaps_mark_word_wraps_as_folds() {
    let gaps = fold::gaps("alpha beta gamma", &["alpha beta", "gamma"]);
    assert_eq!(gaps, vec![None, Some(1)]);
}

#[test]
fn gaps_keep_newlines_as_line_breaks() {
    let gaps = fold::gaps("one\n\ntwo", &["one", "", "two"]);
    assert_eq!(gaps, vec![None, None, None]);
}

#[test]
fn gaps_count_the_spaces_a_character_wrap_leaves_at_the_row_end() {
    assert_eq!(fold::gaps("ab  cd", &["ab  ", "cd"]), vec![None, Some(2)]);
    assert_eq!(fold::gaps("abcdef", &["abc", "def"]), vec![None, Some(0)]);
}

#[test]
fn gaps_keep_the_leading_spaces_a_continuation_row_paints() {
    assert_eq!(fold::gaps("a   b", &["a ", "  b"]), vec![None, Some(1)]);
}

#[test]
fn gaps_give_up_on_rows_the_source_does_not_hold() {
    let gaps = fold::gaps("alpha beta", &["alpha", "bet…", "beta"]);
    assert_eq!(gaps, vec![None, None, None]);
}

#[test]
fn extract_rejoins_a_fold_only_across_its_selected_rows() {
    for (case, rows, (row, hang), spans, want) in [
        (
            "rejoins folded rows without their hang",
            &["• one two", "  three", "next"][..],
            (1, 2),
            &[(0, 0, 11), (1, 0, 11), (2, 0, 11)][..],
            "• one two three\nnext",
        ),
        (
            "breaks a fold whose row above is not selected",
            &["one two", "", "three"],
            (2, 0),
            &[(0, 0, 11), (2, 0, 11)],
            "one two\nthree",
        ),
        (
            "adds no gap for a selection ending inside the hang",
            &["• one two", "  three"],
            (1, 2),
            &[(0, 0, 11), (1, 0, 1)],
            "• one two",
        ),
    ] {
        let folded = Fold {
            gap: 1,
            hang,
            ..Fold::default()
        };
        let folds = Folds {
            x: 0,
            rows: vec![(row, folded)],
        };
        assert_eq!(fold::extract(&buffer(rows), spans, &folds), want, "{case}");
    }
}

#[test]
fn extract_drops_the_hang_of_an_indented_row_but_keeps_its_line_break() {
    let buf = buffer(&["$ for f; do", "    echo $f", "  done"]);
    let folds = Folds {
        x: 0,
        rows: vec![(1, Fold::indented(2)), (2, Fold::indented(2))],
    };
    let spans = [(0, 0, 11), (1, 0, 11), (2, 0, 11)];
    assert_eq!(
        fold::extract(&buf, &spans, &folds),
        "$ for f; do\n  echo $f\ndone"
    );
}

#[test]
fn extract_reads_wide_glyphs_once() {
    let buf = buffer(&["中文 ok"]);
    assert_eq!(
        fold::extract(&buf, &[(0, 0, 11)], &Folds::default()),
        "中文 ok"
    );
}

#[test]
fn wrapped_list_items_copy_as_one_line_each() {
    let text = "- alpha beta gamma delta epsilon\n  - zeta eta theta iota kappa";
    let linked = command_result_linked(text, 20);
    let area = Rect::new(0, 0, 20, linked.len() as u16);
    let mut buf = Buffer::empty(area);
    for (y, line) in linked.lines().iter().enumerate() {
        buf.set_line(0, y as u16, line, area.width);
    }
    let rows = linked
        .folds()
        .iter()
        .enumerate()
        .filter_map(|(y, fold)| Some((y as u16, (*fold)?)))
        .collect();
    let spans: Vec<_> = (0..area.height).map(|y| (y, 2, 19)).collect();
    let copied = fold::extract(&buf, &spans, &Folds { x: 0, rows });
    assert_eq!(
        copied.trim(),
        "• alpha beta gamma delta epsilon\n  ▪ zeta eta theta iota kappa"
    );
}

#[test]
fn rows_a_hard_break_opens_in_a_list_item_copy_without_their_indent() {
    let text = "- **Title**  \n  second line  \n  `third line`";
    let linked = command_result_linked(text, 30);
    let area = Rect::new(0, 0, 30, linked.len() as u16);
    let mut buf = Buffer::empty(area);
    for (y, line) in linked.lines().iter().enumerate() {
        buf.set_line(0, y as u16, line, area.width);
    }
    let rows: Vec<_> = linked
        .folds()
        .iter()
        .enumerate()
        .filter_map(|(y, fold)| Some((y as u16, (*fold)?)))
        .collect();
    assert!(
        rows.iter().all(|(_, fold)| fold.breaks && fold.hang > 0),
        "{rows:?}"
    );
    let spans: Vec<_> = (0..area.height).map(|y| (y, 0, 29)).collect();
    let copied = fold::extract(&buf, &spans, &Folds { x: 0, rows });
    assert_eq!(copied.trim(), "• Title\nsecond line\nthird line");
}

#[test]
fn rows_a_hard_break_opens_in_a_quote_keep_their_bar() {
    let linked = command_result_linked("> quoted one  \n> quoted two", 30);
    let area = Rect::new(0, 0, 30, linked.len() as u16);
    let mut buf = Buffer::empty(area);
    for (y, line) in linked.lines().iter().enumerate() {
        buf.set_line(0, y as u16, line, area.width);
    }
    let rows = linked
        .folds()
        .iter()
        .enumerate()
        .filter_map(|(y, fold)| Some((y as u16, (*fold)?)))
        .collect();
    let spans: Vec<_> = (0..area.height).map(|y| (y, 2, 29)).collect();
    let copied = fold::extract(&buf, &spans, &Folds { x: 0, rows });
    assert_eq!(copied.trim(), "▌ quoted one\n▌ quoted two");
}

#[test]
fn gaps_open_lines_for_a_source_that_starts_with_newlines() {
    let gaps = fold::gaps("\n\nb", &["", "", "b"]);
    assert_eq!(gaps, vec![None, None, None]);
}
