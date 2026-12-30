//! Markdown event-stream parsing: blocks, fences, autolinks, rules, tasks, images, and styles.

use ratatui::style::Modifier;
use vibe_rs::ui::markdown::{parse, render, Block, Sc};
use vibe_rs::ui::theme;

fn text(inline: &[Sc]) -> String {
    inline.iter().map(|sc| sc.0).collect()
}

fn heading(blocks: &[Block]) -> (u8, String) {
    match &blocks[0] {
        Block::Heading(level, inline) => (*level, text(inline)),
        _ => panic!("expected a heading"),
    }
}

#[test]
fn headings_parse_by_level() {
    let blocks = parse("# One\n## Two\n### Three\n#### Four");
    assert_eq!(heading(&blocks[..1]), (1, "One".to_string()));
    assert_eq!(heading(&blocks[1..2]), (2, "Two".to_string()));
    assert_eq!(heading(&blocks[2..3]), (3, "Three".to_string()));
    assert_eq!(heading(&blocks[3..4]), (4, "Four".to_string()));
}

#[test]
fn paragraphs_join_soft_breaks_and_collapse_whitespace() {
    let blocks = parse("first  line\nsecond line");
    let Block::Paragraph(inline) = &blocks[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(inline), "first line second line");
}

#[test]
fn empty_input_yields_no_blocks() {
    assert!(parse("").is_empty());
    assert!(parse("   \n\n  \t").is_empty());
}

#[test]
fn nested_lists_track_depth_and_start_number() {
    let blocks = parse("- a\n  - b\n    - c");
    let Block::List { start, items } = &blocks[0] else {
        panic!("expected a list");
    };
    assert_eq!(*start, None);
    assert_eq!(items.len(), 1);
    assert_eq!(text(&items[0].inline), "a");

    let child = items[0].children.first().expect("nested list");
    let Block::List { items: inner, .. } = child else {
        panic!("expected a nested list");
    };
    assert_eq!(text(&inner[0].inline), "b");
    let grandchild = inner[0].children.first().expect("depth 3");
    let Block::List { items: deepest, .. } = grandchild else {
        panic!("expected a depth-3 list");
    };
    assert_eq!(text(&deepest[0].inline), "c");
}

#[test]
fn ordered_lists_carry_their_start_number() {
    let blocks = parse("2. second\n3. third");
    let Block::List { start, items } = &blocks[0] else {
        panic!("expected a list");
    };
    assert_eq!(*start, Some(2));
    assert_eq!(items.len(), 2);
}

#[test]
fn code_fences_capture_language_and_body() {
    let blocks = parse("```rust\nfn main() {}\n```");
    let Block::Code(lang, lines) = &blocks[0] else {
        panic!("expected a code block");
    };
    assert_eq!(lang, "rust");
    assert_eq!(lines.len(), 1);
    let joined: String = lines[0].iter().map(|s| s.content.clone()).collect();
    assert!(joined.contains("fn main()"));
}

#[test]
fn bare_fences_have_no_language() {
    let blocks = parse("```\nplain\n```");
    let Block::Code(lang, lines) = &blocks[0] else {
        panic!("expected a code block");
    };
    assert!(lang.is_empty());
    assert!(lines[0].iter().any(|span| span.content.contains("plain")));
}

#[test]
fn fence_lang_reads_the_first_info_token() {
    use pulldown_cmark::CodeBlockKind;
    assert_eq!(
        vibe_rs::ui::markdown::fence_lang(&CodeBlockKind::Fenced("rust,no_run".into())),
        "rust"
    );
    assert_eq!(
        vibe_rs::ui::markdown::fence_lang(&CodeBlockKind::Fenced("python ignore".into())),
        "python"
    );
    assert_eq!(
        vibe_rs::ui::markdown::fence_lang(&CodeBlockKind::Indented),
        ""
    );
}

#[test]
fn fence_lines_expand_tabs_to_eight_column_stops() {
    let lines = vibe_rs::ui::markdown::fence_lines("\tlet x = 1;\n\t\treturn x;", "rust");
    let first: String = lines[0].iter().map(|s| s.content.clone()).collect();
    let second: String = lines[1].iter().map(|s| s.content.clone()).collect();
    assert_eq!(first, "        let x = 1;");
    assert_eq!(second, "                return x;");
}

#[test]
fn blockquotes_collect_their_text() {
    let blocks = parse("> quoted words");
    let Block::Quote(inline) = &blocks[0] else {
        panic!("expected a quote");
    };
    assert_eq!(text(inline), "quoted words");
}

fn fg(inline: &[Sc]) -> Option<ratatui::style::Color> {
    inline[0].1.fg
}

#[test]
fn quote_text_is_muted_and_text_after_it_is_not() {
    let blocks = parse("> q\n\nafter");
    let (Block::Quote(quote), Block::Paragraph(after)) = (&blocks[0], &blocks[1]) else {
        panic!("expected a quote then a paragraph");
    };
    assert_eq!(fg(quote), Some(theme::muted()));
    assert_eq!(fg(after), Some(theme::foreground()));
}

#[test]
fn text_after_a_nested_quote_stays_in_the_outer_quote() {
    let blocks = parse("> a\n>\n> > b\n>\n> c\n\nafter");
    let texts: Vec<(String, usize)> = blocks
        .iter()
        .map(|block| match block {
            Block::Quote(inline) => (text(inline), 1),
            Block::Quoted(depth, inner) => match &**inner {
                Block::Quote(inline) => (text(inline), depth + 1),
                _ => panic!("unexpected quoted block"),
            },
            Block::Paragraph(inline) => (text(inline), 0),
            _ => panic!("unexpected block"),
        })
        .collect();
    let expected = [("a", 1), ("b", 2), ("c", 1), ("after", 0)];
    assert_eq!(texts, expected.map(|(t, q)| (t.to_string(), q)));
    let Block::Paragraph(after) = &blocks[3] else {
        panic!("expected a paragraph");
    };
    assert_eq!(fg(after), Some(theme::foreground()));
}

#[test]
fn headings_inside_quotes_keep_the_heading_style() {
    let blocks = parse("> ### h\n\nafter");
    let (Block::Quoted(1, quoted), Block::Paragraph(after)) = (&blocks[0], &blocks[1]) else {
        panic!("expected a quoted heading then a paragraph");
    };
    let Block::Heading(3, heading) = &**quoted else {
        panic!("expected a heading inside the quote");
    };
    assert_eq!(heading[0].1, theme::md_heading(3));
    assert_eq!(fg(after), Some(theme::foreground()));
}

#[test]
fn tables_split_headers_from_rows() {
    let blocks = parse("| a | b |\n| --- | --- |\n| 1 | 2 |");
    let Block::Table { headers, rows, .. } = &blocks[0] else {
        panic!("expected a table");
    };
    assert_eq!(headers.len(), 2);
    assert_eq!(text(&headers[0]), "a");
    assert_eq!(text(&headers[1]), "b");
    assert_eq!(rows.len(), 1);
    assert_eq!(text(&rows[0][0]), "1");
    assert_eq!(text(&rows[0][1]), "2");
}

#[test]
fn tables_inside_list_items_keep_their_cells() {
    let blocks = parse("- intro\n\n  | a | b |\n  | --- | --- |\n  | 1 | 2 |");
    let Block::List { items, .. } = &blocks[0] else {
        panic!("expected a list");
    };
    assert_eq!(text(&items[0].inline), "intro");
    let Block::Table { headers, rows, .. } = &items[0].children[0] else {
        panic!("expected a nested table");
    };
    assert_eq!(text(&headers[1]), "b");
    assert_eq!(text(&rows[0][0]), "1");
}

#[test]
fn bare_urls_autolink_inside_paragraphs() {
    let blocks = parse("see https://example.com/x now");
    let Block::Paragraph(inline) = &blocks[0] else {
        panic!("expected a paragraph");
    };
    let underlined: String = inline
        .iter()
        .filter(|sc| sc.1.add_modifier.contains(Modifier::UNDERLINED))
        .map(|sc| sc.0)
        .collect();
    assert_eq!(underlined, "https://example.com/x");
}

#[test]
fn emphasis_never_forms_inside_a_bare_url_but_still_wraps_one() {
    let italic = |source: &str| -> (String, String) {
        let blocks = parse(source);
        let Block::Paragraph(inline) = &blocks[0] else {
            panic!("expected a paragraph");
        };
        let italic = inline
            .iter()
            .filter(|sc| sc.1.add_modifier.contains(Modifier::ITALIC))
            .map(|sc| sc.0)
            .collect();
        (text(inline), italic)
    };
    let source = "see https://example.com/hello/_somepage_/123 and https://example.com/*a*";
    assert_eq!(italic(source), (source.to_owned(), String::new()));
    assert_eq!(
        italic("_a_ https://example.com/_b_ *https://example.com/c* _d_"),
        (
            "a https://example.com/_b_ https://example.com/c d".to_owned(),
            "ahttps://example.com/cd".to_owned()
        )
    );
    let blocks = parse("**https://example.com/a_b** too");
    let Block::Paragraph(inline) = &blocks[0] else {
        panic!("expected a paragraph");
    };
    let linked_bold: String = inline
        .iter()
        .filter(|sc| {
            sc.1.add_modifier
                .contains(Modifier::BOLD | Modifier::UNDERLINED)
        })
        .map(|sc| sc.0)
        .collect();
    assert_eq!(linked_bold, "https://example.com/a_b");
}

#[test]
fn strikethrough_composes_with_emphasis() {
    let blocks = parse("~~a *b*~~");
    let Block::Paragraph(inline) = &blocks[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(inline), "a b");
    assert!(inline
        .iter()
        .all(|sc| sc.1.add_modifier.contains(Modifier::CROSSED_OUT)));
    let b: String = inline
        .iter()
        .filter(|sc| sc.1.add_modifier.contains(Modifier::ITALIC))
        .map(|sc| sc.0)
        .collect();
    assert_eq!(b, "b");
}

#[test]
fn rules_parse_between_paragraphs() {
    let blocks = parse("a\n\n---\n\nb");
    assert_eq!(blocks.len(), 3);
    assert!(matches!(blocks[0], Block::Paragraph(_)));
    assert!(matches!(blocks[1], Block::Rule));
    assert!(matches!(blocks[2], Block::Paragraph(_)));
}

#[test]
fn rules_accept_all_three_marker_forms() {
    for src in ["---", "***", "___"] {
        let blocks = parse(src);
        assert_eq!(blocks.len(), 1, "{src:?}");
        assert!(matches!(blocks[0], Block::Rule), "{src:?}");
    }
}

#[test]
fn rules_render_as_a_blank_padded_thematic_row() {
    let lines = render("a\n\n---\n\nb", 10);
    let rendered: Vec<String> = lines
        .iter()
        .map(|line| line.spans.iter().map(|s| s.content.as_ref()).collect())
        .collect();
    assert_eq!(
        rendered,
        vec![
            "".to_string(),
            "  a".to_string(),
            "".to_string(),
            "  ────────".to_string(),
            "".to_string(),
            "  b".to_string(),
        ]
    );
    assert_eq!(lines[3].spans[1].style, theme::md_keyline());
}

#[test]
fn rules_lift_out_of_quotes_like_fences() {
    let blocks = parse("> ---");
    assert!(matches!(blocks[0], Block::Rule));
}

#[test]
fn degenerate_widths_render_no_rule_cells() {
    let lines = render("---", 2);
    assert!(!lines
        .iter()
        .any(|line| line.spans.iter().any(|s| s.content.contains('─'))));
}

#[test]
fn task_list_markers_are_separate_from_item_text() {
    let blocks = parse("- [ ] todo\n- [x] done\n- [X] upper\n- [x]ordinary\n- \\[x] literal");
    let Block::List { start, items } = &blocks[0] else {
        panic!("expected a list");
    };
    assert_eq!(*start, None);
    assert_eq!(items.len(), 5);
    for (item, (checked, label)) in items.iter().zip([
        (Some(false), "todo"),
        (Some(true), "done"),
        (Some(true), "upper"),
        (None, "[x]ordinary"),
        (None, "[x] literal"),
    ]) {
        assert_eq!(item.checked, checked);
        assert_eq!(text(&item.inline), label);
    }
}

#[test]
fn alt_text_after_an_inner_link_keeps_the_image_link() {
    let blocks = parse("![see [x](inner) more](img.png)");
    let Block::Paragraph(inline) = &blocks[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(inline), "🖼  see x more");
    let by_link = |id: Option<usize>| -> String {
        inline
            .iter()
            .filter(|sc| sc.2 == id)
            .map(|sc| sc.0)
            .collect()
    };
    assert_eq!(by_link(Some(0)), "🖼  see  more");
    assert_eq!(by_link(Some(1)), "x");
    assert_eq!(by_link(None), "");
}

#[test]
fn text_after_an_autolink_inside_a_link_keeps_the_outer_link() {
    let blocks = parse("[see https://x.io tail](page)");
    let Block::Paragraph(inline) = &blocks[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(inline), "see https://x.io tail");
    let linked: String = inline
        .iter()
        .filter(|sc| sc.2.is_some())
        .map(|sc| sc.0)
        .collect();
    assert_eq!(linked, "see https://x.io tail");
}

#[test]
fn an_image_inside_an_image_keeps_the_outer_target() {
    let blocks = parse("![a ![b](i2.png)](i1.png)");
    let Block::Paragraph(inline) = &blocks[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(inline), "🖼  a 🖼  b");
    let ids: Vec<Option<usize>> = inline.iter().map(|sc| sc.2).collect();
    assert!(ids.iter().all(|id| *id == Some(0)));
}

#[test]
fn images_render_as_an_emoji_prefixed_linked_alt() {
    let blocks = parse("![alt text](https://example.com/i.png) tail");
    let Block::Paragraph(inline) = &blocks[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(inline), "🖼  alt text tail");
    let linked: String = inline
        .iter()
        .filter(|sc| sc.2.is_some())
        .map(|sc| sc.0)
        .collect();
    assert_eq!(linked, "🖼  alt text");
    let underlined: String = inline
        .iter()
        .filter(|sc| sc.1.add_modifier.contains(Modifier::UNDERLINED))
        .map(|sc| sc.0)
        .collect();
    assert_eq!(underlined, "🖼  alt text");
}

#[test]
fn hard_breaks_split_the_rendered_row_soft_breaks_do_not() {
    let Block::Paragraph(inline) = &parse("line one,  \nline two.")[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(inline), "line one,\nline two.");
    let rows: Vec<String> = render("line one,  \nline two.", 40)
        .iter()
        .map(|line| line.spans.iter().map(|s| s.content.as_ref()).collect())
        .collect();
    assert_eq!(
        rows,
        vec![
            "".to_string(),
            "  line one,".to_string(),
            "  line two.".to_string()
        ]
    );

    let Block::Paragraph(soft) = &parse("line one\nline two.")[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(soft), "line one line two.");
    assert_eq!(render("line one\nline two.", 40).len(), 2);
}

#[test]
fn backslash_hard_breaks_also_split_the_row() {
    let rows: Vec<String> = render("line one\\\nline two.", 40)
        .iter()
        .map(|line| line.spans.iter().map(|s| s.content.as_ref()).collect())
        .collect();
    assert_eq!(
        rows,
        vec![
            "".to_string(),
            "  line one".to_string(),
            "  line two.".to_string()
        ]
    );
}

#[test]
fn emphasis_and_strong_style_their_text() {
    let Block::Paragraph(inline) = &parse("plain *italic* **bold**")[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(inline), "plain italic bold");
    let italic: String = inline
        .iter()
        .filter(|sc| sc.1.add_modifier.contains(Modifier::ITALIC))
        .map(|sc| sc.0)
        .collect();
    assert_eq!(italic, "italic");
    let bold: String = inline
        .iter()
        .filter(|sc| sc.1.add_modifier.contains(Modifier::BOLD))
        .map(|sc| sc.0)
        .collect();
    assert_eq!(bold, "bold");
}

#[test]
fn inline_code_keeps_its_text_and_gains_the_code_style() {
    let Block::Paragraph(inline) = &parse("run `cargo test` now")[0] else {
        panic!("expected a paragraph");
    };
    assert_eq!(text(inline), "run cargo test now");
    let code: String = inline
        .iter()
        .filter(|sc| sc.1.fg == Some(theme::md_code_inline()))
        .map(|sc| sc.0)
        .collect();
    assert_eq!(code, "cargo test");
}

#[test]
fn consecutive_hard_breaks_render_a_blank_row() {
    let rows: Vec<String> = render("one\\\n\\\ntwo", 40)
        .iter()
        .map(|line| line.spans.iter().map(|s| s.content.as_ref()).collect())
        .collect();
    assert_eq!(
        rows,
        vec![
            "".to_string(),
            "  one".to_string(),
            "  ".to_string(),
            "  two".to_string(),
        ]
    );
}

#[test]
fn hard_breaks_split_inside_quotes_and_list_items() {
    let quote: Vec<String> = render("> one,  \ntwo", 40)
        .iter()
        .map(|line| line.spans.iter().map(|s| s.content.as_ref()).collect())
        .collect();
    assert_eq!(
        quote,
        vec![
            "".to_string(),
            "".to_string(),
            "  ▌ one,".to_string(),
            "  ▌ two".to_string(),
        ]
    );

    let item: Vec<String> = render("- one,  \ntwo", 40)
        .iter()
        .map(|line| line.spans.iter().map(|s| s.content.as_ref()).collect())
        .collect();
    assert_eq!(
        item,
        vec![
            "".to_string(),
            "  • one,".to_string(),
            "    two".to_string()
        ]
    );
}

#[test]
fn raw_html_shows_as_written() {
    let blocks = parse("<div>shown</div>\n\nsay <b>bold</b> inline");
    let (Block::Paragraph(html), Block::Paragraph(inline)) = (&blocks[0], &blocks[1]) else {
        panic!("expected two paragraphs");
    };
    assert_eq!(text(html), "<div>shown</div>");
    assert_eq!(text(inline), "say bold inline");
}

#[test]
fn autolink_split_extracts_candidates_from_malformed_input() {
    use vibe_rs::ui::markdown::split;
    let runs = split("see (https://example.com/a/b). ok");
    assert_eq!(runs[0].0, "see (");
    assert_eq!(runs[1].0, "https://example.com/a/b");
    assert_eq!(runs[1].1.as_deref(), Some("https://example.com/a/b"));
    assert_eq!(runs[2].0, "). ok");
}

#[test]
fn autolink_trims_leading_brackets_and_trailing_punctuation() {
    use vibe_rs::ui::markdown::split;
    let runs = split("go to [example.com]!");
    assert_eq!(runs[1].0, "example.com");
    assert_eq!(runs[1].1.as_deref(), Some("http://example.com"));
}

#[test]
fn autolink_recognizes_emails_and_rejects_non_hosts() {
    use vibe_rs::ui::markdown::split;
    let email = split("mail me at jane.doe+z@example.com today");
    assert_eq!(email[1].1.as_deref(), Some("mailto:jane.doe+z@example.com"));

    assert!(split("bare http://")[0].1.is_none(), "scheme with no host");
    assert!(split("run localhost now")[0].1.is_none(), "no TLD");
    assert!(split("visit example.42")[0].1.is_none(), "numeric TLD");
    assert!(split("see example.fr/x")[1].1.is_some(), "two-letter TLD");
}

#[test]
fn strikethrough_crosses_out_the_text() {
    let blocks = parse("~~gone~~ kept");
    let Block::Paragraph(inline) = &blocks[0] else {
        panic!("expected a paragraph");
    };
    assert!(inline[0].1.add_modifier.contains(Modifier::CROSSED_OUT));
    assert!(!inline
        .last()
        .unwrap()
        .1
        .add_modifier
        .contains(Modifier::CROSSED_OUT));
}
