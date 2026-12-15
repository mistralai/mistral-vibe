//! Composer defaults to one content row and the loading area to a blank row over one status row, expanding only when needed.

use vibe_rs::app::{App, Severity, Status};
use vibe_rs::clock;
use vibe_rs::todo_tracker::{TodoItem, TodoStatus};
use vibe_rs::turn_summary::NarratorState;
use vibe_rs::ui;
use vibe_rs::ui::notice;

use crate::support::{message, render, rows, session_state};

#[test]
fn empty_and_single_line_composer_take_one_content_row() {
    let mut app = App::default();
    assert_eq!(ui::input_box_height(&app, 80, 24), 3);

    app.chat_input.input = "hello".into();
    assert_eq!(ui::input_box_height(&app, 80, 24), 3);

    app.chat_input.input = "line 1\nline 2".into();
    assert_eq!(ui::input_box_height(&app, 80, 24), 4);

    app.chat_input.input = "line 1\nline 2\nline 3".into();
    assert_eq!(ui::input_box_height(&app, 80, 24), 5);

    app.chat_input.input = (0..30)
        .map(|i| format!("row {i}"))
        .collect::<Vec<_>>()
        .join("\n");
    assert_eq!(
        ui::input_box_height(&app, 80, 24),
        14,
        "capped at 50vh + borders"
    );
    assert_eq!(
        ui::input_box_height(&app, 80, 1),
        3,
        "tiny screen keeps one content row"
    );
}

#[test]
fn loading_area_is_a_blank_row_over_one_status_row_on_empty_and_idle_sessions() {
    let mut app = App::default();
    app.set_status(Status::Ready);
    render(80, 24, |f| app.draw(f));
    assert_eq!(app.view.input_area.height, 3);
    assert_eq!(
        app.view.input_area.y, 20,
        "18 transcript + 2 loading (blank + status) + 3 input + 1 footer"
    );
    assert_eq!(app.view.loading_selection_region.area.height, 2);

    app.view
        .transcript
        .load_snapshot(&session_state("s", vec![message("u1", "user", "hi")]));
    render(80, 24, |f| app.draw(f));
    assert_eq!(app.view.loading_selection_region.area.height, 2);
    assert_eq!(app.rail.area.y, 19);
}

#[test]
fn notice_beside_status_rail_takes_its_own_row_above_the_status_row() {
    let mut app = App::default();
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    app.todo_tracker.record(vec![TodoItem {
        id: "1".into(),
        content: "Ship fix".into(),
        status: TodoStatus::InProgress,
    }]);

    let without_notice = rows(&render(80, 24, |f| app.draw(f)));
    assert_eq!(app.view.loading_selection_region.area.height, 2);
    assert_eq!(without_notice[18].trim(), "", "{without_notice:#?}");
    assert!(without_notice[19].contains("Generating"));
    assert!(without_notice[19].contains("0/1"));

    notice::show(&mut app, Severity::Information, "Copied to clipboard", 4);
    let with_notice = rows(&render(80, 24, |f| app.draw(f)));
    assert_eq!(app.view.loading_selection_region.area.height, 3);
    assert_eq!(with_notice[17].trim(), "", "{with_notice:#?}");
    assert!(with_notice[18].contains("Copied to clipboard"));
    assert!(with_notice[19].contains("Generating"));
    assert!(with_notice[19].contains("0/1"));
}

#[test]
fn narrator_and_short_startup_error_render_on_one_loading_row() {
    let mut app = App::default();
    app.set_status(Status::Ready);
    app.narrator.state = NarratorState::Speaking;
    let screen = rows(&render(80, 24, |f| app.draw(f)));
    assert_eq!(app.view.loading_selection_region.area.height, 2);
    assert!(screen[19].contains("speaking"), "{:?}", screen[19]);

    let mut failed = App::default();
    failed.session.status = Status::Failed;
    failed.session.startup_error = Some("bad config".into());
    let screen = rows(&render(80, 24, |f| failed.draw(f)));
    assert_eq!(failed.view.loading_selection_region.area.height, 2);
    assert!(
        screen[19].contains("Failed to initialize: bad config"),
        "{:?}",
        screen[19]
    );
}

#[test]
fn wrapped_loading_line_with_status_rail_and_notice_never_overlaps() {
    let mut app = App::default();
    app.set_status(Status::Generating {
        since: clock::now(),
    });
    app.todo_tracker.record(vec![TodoItem {
        id: "1".into(),
        content: "Ship fix".into(),
        status: TodoStatus::InProgress,
    }]);

    let without = rows(&render(36, 24, |f| app.draw(f)));
    let wrapped_height = app.view.loading_selection_region.area.height;
    assert!(wrapped_height >= 3, "loading line wrapped: {without:#?}");

    notice::show(&mut app, Severity::Information, "Copied", 4);
    let with = rows(&render(36, 24, |f| app.draw(f)));
    let area = app.view.loading_selection_region.area;
    assert_eq!(area.height, wrapped_height + 1);
    assert_eq!(with[usize::from(area.y)].trim(), "", "{with:#?}");
    let top = usize::from(area.y) + 1;
    assert!(with[top].contains("Copied"), "{:?}", with[top]);
    assert!(!with[top].contains("Generating"), "{:?}", with[top]);
    assert!(with[top + 1].contains("Generating"), "{:?}", with[top + 1]);
}

#[test]
fn squeezed_one_row_loading_area_still_paints_and_marks_sticky_and_failure_notices() {
    let mut app = App::default();
    app.set_status(Status::Ready);
    app.todo_tracker.record(vec![TodoItem {
        id: "1".into(),
        content: "Ship fix".into(),
        status: TodoStatus::InProgress,
    }]);

    notice::show_sticky(&mut app, Severity::Warning, "Cannot switch while busy");
    // 5 rows total: 3 for the 1-line composer + 1 for the footer leaves 1 row for the loading area.
    let screen = rows(&render(80, 5, |f| app.draw(f)));
    let area = app.view.loading_selection_region.area;
    assert_eq!(area.height, 1, "loading area must be squeezed to 1 row");
    assert!(
        screen[usize::from(area.y)].contains("Cannot switch while busy"),
        "{:?}",
        screen[usize::from(area.y)]
    );
    assert!(
        app.overlays
            .notice
            .as_ref()
            .is_some_and(|notice| notice.shown() && notice.answerable()),
        "squeezed sticky notice must be marked shown so a key can dismiss it"
    );
    notice::answered(&mut app);
    assert!(app.overlays.notice.is_none());

    // A failure notice long enough to normally wrap into a block still paints ellipsized on 1 row.
    let long_error = "Failed to save session: ".to_owned() + &"disk full ".repeat(12);
    notice::show_failure(&mut app, Severity::Error, &long_error);
    let screen = rows(&render(80, 5, |f| app.draw(f)));
    let area = app.view.loading_selection_region.area;
    assert_eq!(area.height, 1);
    assert!(
        screen[usize::from(area.y)].contains("Failed to save session"),
        "{:?}",
        screen[usize::from(area.y)]
    );
    assert!(
        app.overlays.notice.as_ref().is_some_and(|n| n.shown()),
        "squeezed failure notice must still be marked shown"
    );
}

#[test]
fn blank_row_separates_a_full_transcript_from_the_generating_row() {
    let mut app = App::default();
    let reply = (1..=40)
        .map(|i| format!("- story line {i}"))
        .collect::<Vec<_>>()
        .join("\n");
    app.view.transcript.load_snapshot(&session_state(
        "s",
        vec![
            message("u1", "user", "tell me a story"),
            message("a1", "assistant", &reply),
        ],
    ));
    app.set_status(Status::Generating {
        since: clock::now(),
    });

    let screen = rows(&render(80, 24, |f| app.draw(f)));
    let area = app.view.loading_selection_region.area;
    assert_eq!(area.height, 2);
    let blank = usize::from(area.y);
    assert!(screen[blank - 1].contains("story line"), "{screen:#?}");
    assert_eq!(screen[blank].trim(), "", "{screen:#?}");
    assert!(screen[blank + 1].contains("Generating"), "{screen:#?}");
}
