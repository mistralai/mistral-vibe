//! Expanding or collapsing an entry holds it steady, then reveals what it uncovered.

use vibe_rs::utils::scroll::{anchored_row, bulk_toggle_anchor, offset_at, reveal, ScrollAnchor};

const VIEWPORT: u16 = 20;

fn anchor(row: i32, height: u16, landing: u16) -> ScrollAnchor {
    ScrollAnchor {
        index: 0,
        row,
        height,
        landing,
        inset: 0,
        key: Some("entry".into()),
        reveal: true,
    }
}

#[test]
fn a_toggled_entry_lands_its_header_on_a_steady_row() {
    for (case, (row, height, landing), header, new_height, want) in [
        ("visible header", (7, 2, 8), 1, 30, 7),
        ("cut-off unchanged", (-5, 40, 0), 1, 40, -5),
        ("collapse from body", (-30, 60, 12), 1, 2, 11),
        ("loop title in gap", (-2, 9, 0), 2, 4, -2),
        ("loop title landing", (-9, 12, 3), 2, 4, 1),
    ] {
        let got = anchored_row(&anchor(row, height, landing), header, new_height);
        assert_eq!(got, want, "{case}");
    }
}

#[test]
fn reveal_scrolls_just_enough_to_show_the_block_top() {
    for (case, top, bottom, want) in [
        ("scrolls just enough", 115, 125, 105),
        ("stops at the block top", 115, 180, 115),
        ("block already in view", 105, 118, 100),
        ("cut-off block top", 99, 150, 100),
    ] {
        assert_eq!(reveal(100, VIEWPORT, top, bottom), want, "{case}");
    }
}

#[test]
fn offset_clamps_to_the_document() {
    assert_eq!(offset_at(100, VIEWPORT, 30), 50);
    assert_eq!(offset_at(100, VIEWPORT, -4), 80);
    assert_eq!(offset_at(100, VIEWPORT, 95), 0);
}

#[test]
fn ctrl_o_while_pinned_keeps_following_the_newest_content() {
    assert_eq!(bulk_toggle_anchor(0, &[(3, -2, 5)], 0), None);
}

#[test]
fn ctrl_o_while_scrolled_up_anchors_the_top_entry() {
    let anchor = bulk_toggle_anchor(12, &[(3, -2, 5), (4, 3, 2)], 0).expect("anchor");
    assert_eq!((anchor.index, anchor.row, anchor.height), (3, -2, 5));
    assert_eq!(
        (anchor.landing, anchor.key, anchor.reveal),
        (0, None, false)
    );
}

#[test]
fn ctrl_o_under_a_pinned_prompt_anchors_the_first_entry_below_it() {
    let anchor = bulk_toggle_anchor(12, &[(3, -2, 5), (4, 3, 4)], 4).expect("anchor");
    assert_eq!((anchor.index, anchor.row, anchor.landing), (4, 3, 4));
}

#[test]
fn ctrl_o_lands_a_header_under_the_pinned_prompt_just_below_it() {
    for (case, entries, inset, new_height, want) in [
        ("hidden header", &[(3, -6, 9), (4, 3, 4)][..], 2, 20, 1),
        ("folding entry", &[(3, -1, 6)], 4, 2, 3),
    ] {
        let anchor = bulk_toggle_anchor(12, entries, inset).expect("anchor");
        assert_eq!(anchored_row(&anchor, 1, new_height), want, "{case}");
    }
}

#[test]
fn a_click_collapse_whose_header_sits_under_the_pinned_prompt_lands_it_on_the_clicked_row() {
    let anchor = ScrollAnchor {
        inset: 3,
        ..anchor(1, 30, 5)
    };
    assert_eq!(anchored_row(&anchor, 1, 2), 4);
}
