//! A list item's paragraphs and blocks keep their source order: only its first paragraph is the item's lead.

use vibe_rs::ui::markdown::{parse, plain, render, Block, Sc};

fn text(inline: &[Sc]) -> String {
    inline.iter().map(|sc| sc.0).collect()
}

/// Each child block of the only item, as a short tag.
fn children(markdown: &str) -> (String, Vec<String>) {
    let blocks = parse(markdown);
    let Block::List { items, .. } = &blocks[0] else {
        panic!("expected a list");
    };
    let tags = items[0]
        .children
        .iter()
        .map(|child| match child {
            Block::Paragraph(inline) => format!("p:{}", text(inline)),
            Block::Code(..) => "code".to_owned(),
            Block::Heading(_, inline) => format!("h:{}", text(inline)),
            Block::Quote(inline) => format!("q:{}", text(inline)),
            Block::List { .. } => "list".to_owned(),
            _ => "other".to_owned(),
        })
        .collect();
    (text(&items[0].inline), tags)
}

fn rows(markdown: &str) -> Vec<String> {
    render(markdown, 40)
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
fn later_paragraphs_follow_the_blocks_before_them() {
    assert_eq!(
        children("- item\n\n  ```\n  code\n  ```\n\n  after the code"),
        (
            "item".to_owned(),
            vec!["code".to_owned(), "p:after the code".to_owned()]
        )
    );
    assert_eq!(
        children("- a\n  - b\n\n  after the sub-list"),
        (
            "a".to_owned(),
            vec!["list".to_owned(), "p:after the sub-list".to_owned()]
        )
    );
    assert_eq!(
        children("1. one\n\n   two\n\n   three"),
        (
            "one".to_owned(),
            vec!["p:two".to_owned(), "p:three".to_owned()]
        )
    );
}

#[test]
fn tight_items_keep_their_text_as_the_lead() {
    assert_eq!(children("- just text"), ("just text".to_owned(), vec![]));
    assert_eq!(
        children("- a\n  - b"),
        ("a".to_owned(), vec!["list".to_owned()])
    );
}

#[test]
fn later_paragraphs_render_on_their_own_rows_under_the_item_text() {
    let rows = rows("1. one\n\n   two\n\n   three\n2. next");
    let at = |needle: &str| rows.iter().position(|row| row.contains(needle)).unwrap();
    assert!(rows.iter().all(|row| !row.contains("onetwo")), "{rows:?}");
    assert!(at("one") < at("two") && at("two") < at("three") && at("three") < at("next"));
    let column = |needle: &str| rows[at(needle)].find(needle).unwrap();
    assert_eq!(column("two"), column("one"), "{rows:?}");
}

#[test]
fn a_heading_inside_an_item_stays_in_the_item() {
    let blocks = parse("1. Intro\n\n   ### Details\n\n   text\n2. next");
    assert_eq!(blocks.len(), 1, "the heading left the list");
    assert_eq!(
        children("1. Intro\n\n   ### Details\n\n   text"),
        (
            "Intro".to_owned(),
            vec!["h:Details".to_owned(), "p:text".to_owned()]
        )
    );
}

#[test]
fn plain_text_hangs_later_paragraphs_under_the_item() {
    assert_eq!(
        plain("1. one\n\n   two\n2. next"),
        "1. one\n   two\n2. next"
    );
    assert_eq!(plain("- a\n  - b\n\n  after"), "- a\n  - b\n  after");
}

#[test]
fn tight_text_after_a_block_stays_apart_from_the_next_block() {
    let fence = "- a\n  ```\n  x\n  ```\n  Then:\n";
    assert_eq!(
        children(&format!("{fence}  # Next")).1,
        vec!["code", "p:Then:", "h:Next"]
    );
    assert_eq!(
        children(&format!("{fence}  > note")).1,
        vec!["code", "p:Then:", "q:note"]
    );
}

#[test]
fn a_heading_or_quote_opening_an_item_keeps_its_text() {
    assert_eq!(
        children("- # Title\n\n  body"),
        (
            "".to_owned(),
            vec!["h:Title".to_owned(), "p:body".to_owned()]
        )
    );
    assert_eq!(
        children("- text\n  # Next"),
        ("text".to_owned(), vec!["h:Next".to_owned()])
    );
    assert_eq!(children("- > note").1, vec!["q:note"]);
}

#[test]
fn a_list_inside_a_quote_keeps_its_items_apart() {
    let blocks = parse("> 1. one\n>\n>    two\n> 2. next");
    let list = blocks.iter().find_map(|block| match block {
        Block::Quoted(_, inner) => match &**inner {
            Block::List { items, .. } => Some(items),
            _ => None,
        },
        _ => None,
    });
    let items = list.expect("a list");
    assert_eq!(text(&items[0].inline), "one");
    assert!(
        matches!(&items[0].children[..], [Block::Paragraph(inline)] if text(inline) == "two"),
        "{:?}",
        items[0].children.len()
    );
}

#[test]
fn headings_and_quotes_in_an_item_hang_under_its_text() {
    let rows = rows("1. one\n\n   ### Two\n\n   > three\n2. next");
    let at = |needle: &str| {
        rows.iter()
            .find(|row| row.contains(needle))
            .unwrap()
            .clone()
    };
    let column = |needle: &str| at(needle).find(needle).unwrap();
    assert_eq!(column("Two"), column("one"), "{rows:?}");
    assert_eq!(column("▌"), column("one"), "{rows:?}");
    assert_eq!(
        plain("1. one\n\n   ### Two\n\n   > three"),
        "1. one\n   Two\n   > three"
    );
}
