//! Table cell geometry inside quotes: cells need the crate-private prepared output.

use super::prepare_uncached;
use crate::utils::graphemes::{char_slice, offset_at_column};

#[test]
fn a_table_inside_a_quoted_list_keeps_its_cells_under_their_text() {
    for markdown in [
        "> - item\n>\n>   | a | b |\n>   |---|---|\n>   | 1 | 2 |",
        "> - item\n>\n>   | 日本 | b |\n>   |---|---|\n>   | 👩\u{200d}💻 | cafe\u{301} |",
    ] {
        let prepared = prepare_uncached(markdown, 50);
        assert!(!prepared.cells().is_empty());
        for cell in prepared.cells() {
            let row: String = prepared.lines()[cell.area.y as usize]
                .spans
                .iter()
                .map(|span| span.content.as_ref())
                .collect();
            let start = offset_at_column(&row, cell.spans[0].x0);
            let text = char_slice(&row, start..row.chars().count());
            assert!(text.starts_with(&*cell.text), "{row:?} {:?}", cell.text);
        }
    }
}
