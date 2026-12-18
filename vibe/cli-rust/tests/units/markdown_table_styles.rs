//! Markdown table header cells: the header style under each span's own inline style.

use ratatui::style::{Modifier, Style};
use vibe_rs::ui::markdown::render;
use vibe_rs::ui::theme;

fn style_of(text: &str, content: &str) -> Style {
    render(text, 80)
        .iter()
        .flat_map(|line| line.spans.iter())
        .find(|span| span.content.contains(content))
        .map(|span| span.style)
        .unwrap_or_else(|| panic!("no span with {content:?}"))
}

#[test]
fn header_cells_keep_inline_code_italics_and_link_styles() {
    let table = "| plain | `code` | *italic* | [link](https://mistral.ai) |\n| --- | --- | --- | --- |\n| a | b | c | d |";
    let header = theme::md_table_header();
    assert_eq!(style_of(table, "plain"), header);
    assert_eq!(style_of(table, "code").fg, Some(theme::md_code_inline()));
    let italic = style_of(table, "italic");
    assert_eq!(italic.fg, header.fg);
    assert!(italic
        .add_modifier
        .contains(Modifier::ITALIC | Modifier::BOLD));
    let link = style_of(table, "link");
    assert_eq!(link.fg, Some(theme::md_link()));
    assert!(link.add_modifier.contains(Modifier::UNDERLINED));
}
