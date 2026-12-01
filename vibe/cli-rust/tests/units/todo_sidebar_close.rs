//! Esc undocks the plan panel only while a frame actually showed it.

use vibe_rs::todo_tracker::TodoSidebar;

fn sidebar(open: bool, visible: bool) -> TodoSidebar {
    TodoSidebar {
        open,
        visible,
        ..TodoSidebar::default()
    }
}

#[test]
fn only_a_panel_a_frame_showed_takes_the_escape() {
    for (case, visible, takes, open_after) in [
        ("docked panel takes it", true, true, false),
        ("dropped column passes it", false, false, true),
    ] {
        let mut panel = sidebar(true, visible);

        assert_eq!(panel.close(), takes, "{case}");
        assert_eq!(panel.open, open_after, "{case}");
    }
}

#[test]
fn a_second_escape_before_the_next_frame_passes_through() {
    let mut panel = sidebar(true, true);
    panel.close();

    assert!(!panel.close());
}
