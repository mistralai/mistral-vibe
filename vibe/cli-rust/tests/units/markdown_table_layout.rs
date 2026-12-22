//! Markdown table column widths, alignment and link positions.

use ratatui::layout::Rect;
use vibe_rs::ui::markdown::{render, screen_links, MarkdownCache};

fn rows(text: &str, width: u16) -> Vec<String> {
    render(text, width)
        .iter()
        .map(|line| {
            line.spans
                .iter()
                .map(|span| span.content.as_ref())
                .collect::<String>()
        })
        .filter(|row| !row.trim().is_empty())
        .collect()
}

#[test]
fn wide_prose_column_gets_the_space_long_tokens_cannot_use() {
    let table = "| Path | Notes |\n| --- | --- |\n\
        | src/very/long/path/to/a/module/file_name.rs | This change updates the parser so that the row is handled correctly and adds a regression test |";
    let rendered = rows(table, 60);
    assert_eq!(rendered.len(), 7, "{rendered:#?}");
    assert!(rendered.iter().all(|row| row.chars().count() <= 60));
}

#[test]
fn whole_words_win_when_the_row_count_ties() {
    let table = "| Owner | Change |\n| --- | --- |\n| engineering-le-chat | adds hooks |";
    let rendered = rows(table, 40);
    assert!(
        rendered
            .iter()
            .any(|row| row.contains("engineering-le-chat")),
        "{rendered:#?}"
    );
}

#[test]
fn tables_that_fit_keep_their_natural_layout() {
    let table = "| A | B |\n| --- | --- |\n| one | two |";
    assert_eq!(rows(table, 40).len(), 5);
}

#[test]
fn alignment_keeps_the_grid_and_defaults_to_left() {
    let table = "| A | B | C | D |\n| --- | :--- | :---: | ---: |\n| aa | bb | cc | 界 |";
    assert_eq!(
        rows(table, 35),
        [
            "  ┌───────┬───────┬───────┬───────┐",
            "  │ A     │ B     │   C   │     D │",
            "  ├───────┼───────┼───────┼───────┤",
            "  │ aa    │ bb    │  cc   │    界 │",
            "  └───────┴───────┴───────┴───────┘",
        ]
    );
}

#[test]
fn wrapped_headers_and_links_align_each_line_independently() {
    let table = "| Alpha go | Bravo go |\n| :---: | ---: |\n\
        | [three go](https://a.io) | [three 界](https://b.io) |";
    let rendered = rows(table, 21);
    assert_eq!(rendered[1], "  │ Alpha  │  Bravo │");
    assert_eq!(rendered[2], "  │   go   │     go │");
    assert_eq!(rendered[4], "  │ three  │  three │");
    assert_eq!(rendered[5], "  │   go   │     界 │");

    let prepared = MarkdownCache::default().prepare(0, 0, 21, 0, || table.to_owned());
    let links = screen_links(prepared.linked(), true, Rect::new(0, 0, 21, 10), 0);
    assert_eq!(links.len(), 2);
    assert_eq!(links[0].rows(), [(5, 4, 5), (6, 6, 2)]);
    assert_eq!(links[1].rows(), [(5, 14, 5), (6, 17, 2)]);
}

#[test]
fn narrow_terminals_never_overflow() {
    let table = "| Alpha | Beta | Gamma | Delta |\n| --- | --- | --- | --- |\n| one two three | four five | six | seven eight nine |";
    for width in 8..40 {
        for row in rows(table, width) {
            assert!(row.chars().count() <= width as usize, "{width}: {row}");
        }
    }
}
