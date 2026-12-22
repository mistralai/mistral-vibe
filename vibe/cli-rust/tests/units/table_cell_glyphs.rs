//! Table-cell selection maps display columns to whole graphemes of the logical cell text.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;

use vibe_rs::app::App;
use vibe_rs::selection::{self, region, Granularity, TableCellHit, TableCellKey, TableCellSpan};
use vibe_rs::utils::graphemes::{column_at_offset, offset_at_column};

const ZWJ: &str = "a\u{1f469}\u{200d}\u{1f4bb}b";
const CELL: &str = "日本語 ok \u{1f469}\u{200d}\u{1f4bb} cafe\u{301} end";

#[test]
fn ascii_columns_and_offsets_match() {
    for at in 0..5 {
        assert_eq!(offset_at_column("abcde", at), usize::from(at));
        assert_eq!(column_at_offset("abcde", usize::from(at)), at);
    }
    assert_eq!(offset_at_column("abcde", 9), 4);
}

#[test]
fn either_half_of_a_wide_glyph_maps_to_its_char() {
    let columns: Vec<usize> = (0..8).map(|at| offset_at_column("日本語 ok", at)).collect();
    assert_eq!(columns, [0, 0, 1, 1, 2, 2, 3, 4]);
    assert_eq!(offset_at_column("日本語", 9), 2);
    assert_eq!(column_at_offset("日本語 ok", 2), 4);
    assert_eq!(column_at_offset("日本語 ok", 4), 7);
}

#[test]
fn a_zwj_sequence_is_one_wide_glyph() {
    let columns: Vec<usize> = (0..4).map(|at| offset_at_column(ZWJ, at)).collect();
    assert_eq!(columns, [0, 1, 1, 4]);
    assert_eq!(column_at_offset(ZWJ, 4), 3);
    assert_eq!(column_at_offset(ZWJ, 5), 4);
}

#[test]
fn a_combining_mark_stays_with_its_base_char() {
    let text = "cafe\u{301}!";
    assert_eq!(offset_at_column(text, 3), 3);
    assert_eq!(offset_at_column(text, 4), 5);
    assert_eq!(column_at_offset(text, 5), 4);
    assert_eq!(column_at_offset(text, 6), 5);
}

fn cell_app() -> (App, Rect) {
    let chat = Rect::new(0, 0, 60, 3);
    let mut app = App::default();
    app.view.selection_region.area = chat;
    app.view.table_hitmap.push(TableCellHit {
        key: TableCellKey {
            entry_id: "assistant".to_owned(),
            table: 0,
            row: 1,
            column: 1,
        },
        area: Rect::new(10, 1, 24, 1),
        spans: vec![TableCellSpan {
            y: 1,
            x0: 11,
            x1: 31,
            text_start: 0,
            text_end: CELL.chars().count(),
        }],
        text: CELL.into(),
    });
    (app, chat)
}

#[test]
fn a_drag_between_wide_glyph_halves_highlights_and_copies_whole_glyphs() {
    let (mut app, chat) = cell_app();
    selection::press(&mut app, (14, 1));
    selection::drag(&mut app, (27, 1));

    let buf = Buffer::empty(chat);
    assert_eq!(region::spans(&app, &buf, chat), vec![(1, 13, 27)]);
    assert_eq!(
        region::extract_document(&app).as_deref(),
        Some("本語 ok \u{1f469}\u{200d}\u{1f4bb} cafe\u{301}")
    );
}

#[test]
fn a_word_with_a_combining_mark_selects_whole() {
    let (mut app, chat) = cell_app();
    selection::press(&mut app, (27, 1));
    app.selection.granularity = Granularity::Word;

    let buf = Buffer::empty(chat);
    assert_eq!(region::spans(&app, &buf, chat), vec![(1, 24, 27)]);
    assert_eq!(
        region::extract_document(&app).as_deref(),
        Some("cafe\u{301}")
    );
}

#[test]
fn a_word_click_on_a_space_selects_only_the_space() {
    let (mut app, chat) = cell_app();
    selection::press(&mut app, (20, 1));
    app.selection.granularity = Granularity::Word;

    let buf = Buffer::empty(chat);
    assert_eq!(region::spans(&app, &buf, chat), vec![(1, 20, 20)]);
    assert_eq!(region::extract_document(&app).as_deref(), Some(" "));
}

#[test]
fn a_paragraph_covers_the_whole_cell_width() {
    let (mut app, chat) = cell_app();
    selection::press(&mut app, (31, 1));
    app.selection.granularity = Granularity::Paragraph;

    let buf = Buffer::empty(chat);
    assert_eq!(region::spans(&app, &buf, chat), vec![(1, 11, 31)]);
    assert_eq!(region::extract_document(&app).as_deref(), Some(CELL));
}
