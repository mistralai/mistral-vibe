//! `ScrollPane`: scrolling stops at either end of what the pane last rendered.

use vibe_rs::utils::scroll::ScrollPane;

fn pane(scroll: usize) -> ScrollPane {
    let mut pane = ScrollPane {
        scroll,
        ..ScrollPane::default()
    };
    pane.fit(50, 10);
    pane
}

#[test]
fn scrolling_stops_at_the_last_full_page_and_the_top() {
    let mut pane = pane(0);
    pane.scroll_by(true, 100);
    assert_eq!(pane.scroll, 40);
    pane.scroll_by(false, 100);
    assert_eq!(pane.scroll, 0);
    pane.scroll_to(usize::MAX);
    assert_eq!(pane.scroll, 40);
}

#[test]
fn a_page_is_the_lines_the_pane_shows() {
    let mut pane = pane(5);
    pane.page(true);
    assert_eq!(pane.scroll, 15);
    pane.page(false);
    assert_eq!(pane.scroll, 5);
}

#[test]
fn fitting_shorter_content_pulls_the_scroll_back_in_range() {
    let mut pane = pane(40);
    pane.fit(12, 10);
    assert_eq!(pane.scroll, 2);
}
