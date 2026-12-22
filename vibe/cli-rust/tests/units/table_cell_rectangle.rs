//! A drag from one table cell into another selects the rectangle of whole cells and copies it as TSV.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;

use vibe_rs::app::App;
use vibe_rs::selection::{self, region, ScrollTarget, TableCellHit, TableCellKey, TableCellSpan};

const GRID: [[&str; 3]; 3] = [["h0", "h1", "h2"], ["a\tb", "c", ""], ["x", "ab\ncd", "z"]];

fn cell(row: usize, column: usize, text: &str) -> TableCellHit {
    let area = Rect::new(1 + 10 * column as u16, 1 + 2 * row as u16, 9, 1);
    let len = text.chars().count();
    TableCellHit {
        key: TableCellKey {
            entry_id: "assistant".to_owned(),
            table: 0,
            row,
            column,
        },
        area,
        spans: (len > 0)
            .then(|| TableCellSpan {
                y: area.y,
                x0: area.x + 1,
                x1: area.x + len as u16,
                text_start: 0,
                text_end: len,
            })
            .into_iter()
            .collect(),
        text: text.into(),
    }
}

fn grid_app(height: u16) -> (App, Rect) {
    let chat = Rect::new(0, 0, 40, height);
    let mut app = App::default();
    app.view.selection_region.area = chat;
    for (row, texts) in GRID.iter().enumerate() {
        for (column, text) in texts.iter().enumerate() {
            app.view.table_hitmap.push(cell(row, column, text));
        }
    }
    (app, chat)
}

fn drag(app: &mut App, path: &[(u16, u16)]) {
    selection::press(app, path[0]);
    for &at in &path[1..] {
        selection::drag(app, at);
    }
}

#[test]
fn a_drag_into_another_cell_selects_and_paints_whole_cells() {
    let (mut app, chat) = grid_app(8);
    drag(&mut app, &[(2, 3), (23, 5)]);

    assert_eq!(
        region::extract_document(&app).as_deref(),
        Some("a b\tc\t\nx\tab cd\tz")
    );
    let spans = region::spans(&app, &Buffer::empty(chat), chat);
    assert_eq!(
        spans,
        vec![
            (3, 2, 4),
            (3, 12, 12),
            (3, 22, 22),
            (5, 2, 2),
            (5, 12, 16),
            (5, 22, 22)
        ]
    );
}

#[test]
fn a_drag_from_an_empty_cell_selects_the_rectangle() {
    let (mut app, _) = grid_app(8);
    drag(&mut app, &[(25, 3), (2, 5)]);

    assert_eq!(
        region::extract_document(&app).as_deref(),
        Some("a b\tc\t\nx\tab cd\tz")
    );
}

#[test]
fn a_rectangle_reaching_the_header_row_copies_it_first() {
    let (mut app, _) = grid_app(8);
    drag(&mut app, &[(12, 5), (2, 1)]);

    assert_eq!(
        region::extract_document(&app).as_deref(),
        Some("h0\th1\na b\tc\nx\tab cd")
    );
}

#[test]
fn a_pointer_past_the_table_clamps_to_its_last_row_and_column() {
    let (mut app, _) = grid_app(8);
    drag(&mut app, &[(12, 3), (39, 7)]);

    assert_eq!(
        region::extract_document(&app).as_deref(),
        Some("c\t\nab cd\tz")
    );
}

#[test]
fn a_border_beside_the_anchor_keeps_the_in_cell_selection() {
    let (mut app, _) = grid_app(8);
    drag(&mut app, &[(2, 3), (10, 3)]);
    assert_eq!(region::extract_document(&app).as_deref(), Some("a\tb"));

    drag(&mut app, &[(2, 3), (2, 4)]);
    assert_eq!(region::extract_document(&app).as_deref(), Some("a\tb"));
}

#[test]
fn moving_back_into_the_anchor_cell_selects_its_text_again() {
    let (mut app, _) = grid_app(8);
    drag(&mut app, &[(2, 3), (23, 5), (2, 3)]);

    assert_eq!(region::extract_document(&app).as_deref(), Some("a"));
}

#[test]
fn rows_off_screen_are_copied_but_not_painted() {
    let (mut app, chat) = grid_app(4);
    drag(&mut app, &[(2, 1), (12, 3)]);
    app.view.selection_region.top = -2;

    assert_eq!(
        region::extract_document(&app).as_deref(),
        Some("h0\th1\na b\tc")
    );
    let spans = region::spans(&app, &Buffer::empty(chat), chat);
    assert_eq!(spans, vec![(1, 2, 4), (1, 12, 12)]);
}

#[test]
fn an_upward_drag_onto_a_border_keeps_the_row_nearer_the_anchor() {
    let (mut app, _) = grid_app(8);
    drag(&mut app, &[(12, 5), (12, 2)]);

    assert_eq!(region::extract_document(&app).as_deref(), Some("c\nab cd"));
}

fn single_app(rows: &[&str], columns: usize) -> App {
    let mut app = App::default();
    app.view.selection_region.area = Rect::new(0, 0, 40, 8);
    for (index, text) in rows.iter().enumerate() {
        app.view
            .table_hitmap
            .push(cell(index / columns, index % columns, text));
    }
    app
}

#[test]
fn a_single_column_rectangle_copies_one_cell_per_line() {
    let mut app = single_app(&["h", "a", "b"], 1);
    drag(&mut app, &[(2, 1), (2, 5)]);

    assert_eq!(region::extract_document(&app).as_deref(), Some("h\na\nb"));
}

#[test]
fn a_header_only_table_copies_its_header_row() {
    let mut app = single_app(&["h0", "h1", "h2"], 3);
    drag(&mut app, &[(2, 1), (22, 1)]);

    assert_eq!(
        region::extract_document(&app).as_deref(),
        Some("h0\th1\th2")
    );
}

#[test]
fn a_field_starting_with_a_quote_is_quoted_for_spreadsheets() {
    let mut app = single_app(&["\"quoted\" text", "plain \"inner\"\r"], 2);
    drag(&mut app, &[(2, 1), (12, 1)]);

    assert_eq!(
        region::extract_document(&app).as_deref(),
        Some("\"\"\"quoted\"\" text\"\tplain \"inner\" ")
    );
}

#[test]
fn a_drag_held_in_an_empty_cell_at_the_edge_auto_scrolls() {
    let chat = Rect::new(0, 0, 40, 12);
    let mut app = App::default();
    app.view.selection_region.area = chat;
    app.view.selection_region.scroll_target = ScrollTarget::Transcript;
    app.view.selection_region.scroll_area = chat;
    app.view
        .selection_scrollbar
        .update(Rect::new(39, 0, 1, 12), 100, 12, 40);
    let mut empty = cell(0, 0, "");
    empty.area = Rect::new(10, 11, 9, 1);
    app.view.table_hitmap.push(empty);

    drag(&mut app, &[(12, 11), (13, 11)]);

    assert!(app.selection.region.as_ref().unwrap().edge_scroll > 0);
}
