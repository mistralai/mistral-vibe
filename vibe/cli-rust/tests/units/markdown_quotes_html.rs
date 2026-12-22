//! Blocks inside a blockquote keep its bars, one per level, and raw HTML shows its text.

use vibe_rs::ui::markdown::{parse, plain, render, Block};

fn rows(markdown: &str) -> Vec<String> {
    render(markdown, 50)
        .iter()
        .map(|line| {
            line.spans
                .iter()
                .map(|s| s.content.as_ref())
                .collect::<String>()
        })
        .map(|row| row.trim_end().to_owned())
        .filter(|row| !row.is_empty())
        .collect()
}

#[test]
fn lists_code_and_headings_inside_a_quote_keep_its_bar_across_the_gaps() {
    assert_eq!(
        rows("> intro\n>\n> - a\n> - b\n>\n> ## Title\n>\n> ```\n> code\n> ```"),
        [
            "  ▌ intro",
            "  ▌",
            "  ▌ • a",
            "  ▌ • b",
            "  ▌",
            "  ▌",
            "  ▌ Title",
            "  ▌",
            "  ▌ ┌────────────────────────────────────────────┐",
            "  ▌ │ code                                       │",
            "  ▌ └────────────────────────────────────────────┘",
        ]
    );
}

#[test]
fn nested_quotes_draw_one_bar_per_level() {
    assert_eq!(
        rows("> a\n> > b\n> > > c\n>\n> back"),
        [
            "  ▌ a",
            "  ▌",
            "  ▌ ▌ b",
            "  ▌ ▌",
            "  ▌ ▌ ▌ c",
            "  ▌",
            "  ▌ back"
        ]
    );
    assert_eq!(plain("> a\n>\n> > b"), "> a\n\n> > b");
}

#[test]
fn two_quotes_side_by_side_stay_apart() {
    assert_eq!(
        rows("> first quote\n\n> second quote"),
        ["  ▌ first quote", "  ▌ second quote"]
    );
    assert_eq!(
        rows("> one quote\n>\n> two paragraphs"),
        ["  ▌ one quote", "  ▌", "  ▌ two paragraphs"]
    );
    // Two inner quotes inside one outer quote keep only its bar between them.
    assert_eq!(rows("> > a\n>\n> > b"), ["  ▌ ▌ a", "  ▌", "  ▌ ▌ b"]);
    assert_eq!(rows("> > a\n\n> > b"), ["  ▌ ▌ a", "  ▌ ▌ b"]);
}

#[test]
fn a_quoted_list_wraps_behind_the_bar() {
    assert_eq!(
        rows("> - a long item that should wrap across several rows inside the quote bar"),
        [
            "  ▌ • a long item that should wrap across several",
            "  ▌   rows inside the quote bar",
        ]
    );
    assert_eq!(plain("> - a\n> - b"), "> - a\n> - b");
}

#[test]
fn rules_and_tables_still_lift_out_of_quotes() {
    assert!(matches!(parse("> ---")[0], Block::Rule));
    assert!(matches!(
        parse("> | a |\n> |---|\n> | 1 |")[0],
        Block::Table { .. }
    ));
}

#[test]
fn html_blocks_show_as_written() {
    assert_eq!(
        rows("<div>\nblock html\n</div>\n\nafter"),
        ["  <div>", "  block html", "  </div>", "  after"]
    );
    assert_eq!(
        rows("<details>\n<summary>Click</summary>\n\nHidden **text** here.\n\n</details>"),
        [
            "  <details>",
            "  <summary>Click</summary>",
            "  Hidden text here.",
            "  </details>"
        ]
    );
    assert_eq!(
        rows("<pre>\r\n\tone tab\r\n</pre>"),
        ["  <pre>", "          one tab", "  </pre>"]
    );
    assert_eq!(
        rows("<div title=\"a > b\">\n<pre>\n  indented\n</pre>\n</div>"),
        [
            "  <div title=\"a > b\">",
            "  <pre>",
            "    indented",
            "  </pre>",
            "  </div>"
        ]
    );
}

#[test]
fn inline_tags_split_across_quoted_lines_act_inline() {
    assert_eq!(
        rows("> see <span\n> class=\"x\">x</span>\n\n<div>\nblock\n</div>"),
        ["  ▌ see x", "  <div>", "  block", "  </div>"]
    );
    assert_eq!(rows("> one<br\n> />two"), ["  ▌ one", "  ▌ two"]);
}

#[test]
fn html_blocks_keep_each_line_indent_behind_a_tab() {
    assert_eq!(
        rows(">\t<div>\n>\t  x\n>\t</div>"),
        ["  ▌   <div>", "  ▌     x", "  ▌   </div>"]
    );
}

#[test]
fn inline_br_breaks_the_line_and_other_inline_tags_drop() {
    assert_eq!(
        rows("one<br>two<br/>three <b>bold</b>"),
        ["  one", "  two", "  three bold"]
    );
}

#[test]
fn inline_underlines_nest_without_leaking_into_other_blocks_or_cells() {
    use ratatui::style::Modifier;

    let source = "<u>one <U>two</U> three</u> four </u> `literal <u>`\n\n<u>open\n\nplain\n\n| <u>left | right |\n|---|---|\n\n<u class=\"x\">styled</u> <u-note>note</u-note> <ul>list <u title=https://x.io/>slash</u> <U\nclass=\"y\">split</u>";
    let lines = render(source, 80);
    let underlined: Vec<_> = lines
        .iter()
        .flat_map(|line| &line.spans)
        .filter(|span| span.style.add_modifier.contains(Modifier::UNDERLINED))
        .map(|span| span.content.as_ref())
        .collect();
    assert_eq!(
        underlined,
        ["one two three", "open", "left", "styled", "slash", "split"]
    );
    assert!(plain(source).contains("literal <u>"));
}

#[test]
fn quoted_blocks_inside_an_item_hang_under_its_text() {
    let rows = rows("1. one\n\n   > > deep\n\n   > - quoted item");
    let column = |needle: &str| {
        let row = rows.iter().find(|row| row.contains(needle)).unwrap();
        row.find('▌').unwrap()
    };
    let item = rows[0].find("one").unwrap();
    assert_eq!(column("deep"), item, "{rows:?}");
    assert_eq!(column("quoted item"), item, "{rows:?}");
    assert_eq!(plain("1. one\n\n   > > deep"), "1. one\n   > > deep");
}

#[test]
fn a_br_inside_a_table_cell_reads_as_a_space() {
    let Block::Table { rows, .. } = &parse("| a |\n|---|\n| one<br>two |")[0] else {
        panic!("expected a table");
    };
    let cell: String = rows[0][0].iter().map(|sc| sc.0).collect();
    assert_eq!(cell, "one two");
}
