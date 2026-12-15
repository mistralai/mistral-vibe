//! A wrapped tip still fits beside a rail chip and a copy notice.

use vibe_rs::app::{App, Severity, Status};
use vibe_rs::clock;
use vibe_rs::todo_tracker::{TodoItem, TodoStatus};
use vibe_rs::ui::{self, notice};
use vibe_rs::user_hints::catalog::TipContext;
use vibe_rs::user_hints::{Mode, UserHints, WORKING_DELAY};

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

fn screen_with_notice(app: &mut App) -> Vec<String> {
    render(60, 30, |frame| ui::draw(app, frame));
    notice::show(app, Severity::Information, "Copied to clipboard", 4);
    rows(&render(60, 30, |frame| ui::draw(app, frame)))
}

#[test]
fn working_tip_wraps_with_rail_and_copy_notice() {
    let rows = screen_with_notice(&mut working_app());
    let first = rows
        .iter()
        .position(|row| row.contains("Tip: Press Ctrl+G"))
        .expect("tip starts");
    assert!(
        rows[first + 1].contains("external editor ($EDITOR)."),
        "{rows:#?}"
    );
    assert!(rows.iter().any(|row| row.contains("Copied to clipboard")));
}

#[test]
fn the_working_tip_disappears_when_the_composer_returns_to_idle() {
    let mut app = working_app();
    let rows_with_tip = screen_with_notice(&mut app);
    assert!(rows_with_tip.iter().any(|row| row.contains("Tip:")));
    app.set_status(Status::Ready);
    let idle = rows(&render(60, 30, |frame| ui::draw(&mut app, frame)));
    assert!(!idle
        .iter()
        .any(|row| row.contains("Tip:") || row.contains("$EDITOR")));
}
