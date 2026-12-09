//! Table cell geometry inside quotes: cells need the crate-private prepared output.

use super::prepare_uncached;

#[test]
fn a_table_inside_a_quoted_list_keeps_its_cells_under_their_text() {
    let prepared = prepare_uncached(
        "> - item\n>\n>   | a | b |\n>   |---|---|\n>   | 1 | 2 |",
        50,
    );
    assert!(!prepared.cells().is_empty());
    for cell in prepared.cells() {
        let row: String = prepared.lines()[cell.area.y as usize]
            .spans
            .iter()
            .map(|span| span.content.as_ref())
            .collect();
        let text: String = row.chars().skip(cell.spans[0].x0 as usize).collect();
        assert!(text.starts_with(&*cell.text), "{row:?} {:?}", cell.text);
    }
}
