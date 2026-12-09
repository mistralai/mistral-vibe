//! A tip keeps to one row, cut with an ellipsis, while a rail chip and the copy notice show.

use vibe_rs::app::{App, Severity, Status};
use vibe_rs::clock;
use vibe_rs::todo_tracker::{TodoItem, TodoStatus};
use vibe_rs::ui::{self, notice};
use vibe_rs::user_hints::catalog::TipContext;
use vibe_rs::user_hints::{Mode, UserHints, COMPLETION_MIN_TURN, WORKING_DELAY};

use crate::support::wired::generating;
use crate::support::{render, rows};

const TIP: &str = "Press `Ctrl+G` to edit your current draft in your external editor (`$EDITOR`).";

fn tip_app() -> App {
    let mut app = App::default();
    app.todo_tracker.record(vec![TodoItem {
        id: "1".into(),
        content: "Run the suite".into(),
        status: TodoStatus::InProgress,
    }]);
    app.user_hints = UserHints::with_mode(Mode::Forced(TIP));
    app
}

fn working_app() -> App {
    let mut app = tip_app();
    app.set_status(generating());
    let now = clock::now();
    app.user_hints.on_turn_started(None, now);
    app.user_hints
        .on_working_due(now + WORKING_DELAY, TipContext::default(), true);
    app
}

fn completion_app() -> App {
    let mut app = tip_app();
    app.set_status(Status::Ready);
    for turn in 1..=COMPLETION_MIN_TURN {
        let id = format!("t{turn}");
        app.user_hints.on_turn_started(Some(&id), clock::now());
        app.user_hints
            .on_turn_completed(Some(&id), true, TipContext::default(), true);
    }
    app
}

/// The rows of a 72-column screen once the tip painted and the copy notice showed: the tip's row index, and all rows.
fn screen_with_notice(app: &mut App) -> (usize, Vec<String>) {
    render(72, 30, |frame| ui::draw(app, frame));
    notice::show(app, Severity::Information, "Copied to clipboard", 4);
    let rows = rows(&render(72, 30, |frame| ui::draw(app, frame)));
    let tip: Vec<usize> = (0..rows.len())
        .filter(|&y| rows[y].contains("Tip:") || rows[y].contains("EDITOR"))
        .collect();
    assert_eq!(tip.len(), 1, "tip is not one row: {rows:#?}");
    assert!(rows[tip[0]].contains('…'), "tip not cut: {}", rows[tip[0]]);
    (tip[0], rows)
}

#[test]
fn working_tip_stays_one_row_with_rail_and_copy_notice() {
    let (_, rows) = screen_with_notice(&mut working_app());
    assert!(rows.iter().any(|row| row.contains("Copied to clipboard")));
}

#[test]
fn completion_tip_stays_one_row_under_the_copy_notice_beside_the_rail() {
    let (tip, rows) = screen_with_notice(&mut completion_app());
    assert!(
        rows[tip - 1].contains("Copied to clipboard"),
        "notice not above the tip: {rows:#?}"
    );
    assert!(rows[tip].contains("0/1"), "rail chip not beside the tip");
}
