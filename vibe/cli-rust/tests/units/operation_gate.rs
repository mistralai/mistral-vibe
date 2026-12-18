//! One operation in flight, one gate, a bounded waiting list: what holds actions back and what Esc and Tab cancel.

use crossterm::event::KeyCode;
use vibe_rs::app::Status;
use vibe_rs::commands::gate::{self, Blocker};
use vibe_rs::commands::waiting::{self, Waiting};
use vibe_rs::message_queue::{self as mq, Cancel};
use vibe_rs::operation::{self, Kind};

use crate::feedback_support::notice_text;
use crate::support::compacting;
use crate::support::wired::Wired;

#[tokio::test]
async fn an_operation_in_flight_holds_back_commands_and_shell_on_an_idle_session() {
    let mut wired = Wired::ready();
    compacting(&mut wired.app);

    assert_eq!(
        gate::busy(&wired.app, false, false),
        Some(Blocker::Operation)
    );
    assert_eq!(gate::shell(&wired.app), Some(Blocker::Operation));
    assert!(!wired.submit("/clear"));
    assert_eq!(waiting::next_command(&wired.app), Some("/clear"));
}

#[tokio::test]
async fn a_second_operation_cannot_begin_while_one_runs() {
    let mut wired = Wired::ready();
    assert!(operation::begin(&mut wired.app, Kind::Clear).is_some());

    assert!(operation::begin(&mut wired.app, Kind::Retry).is_none());
    assert_eq!(
        wired.app.operation.as_ref().map(|op| op.kind),
        Some(Kind::Clear)
    );
}

#[tokio::test]
async fn an_interrupt_armed_for_an_unqueued_turn_spares_a_queued_one() {
    let mut wired = Wired::ready();
    wired.app.queue.cancelled = Some(Cancel::Unqueued);

    assert!(!mq::take_cancel(&mut wired.app, Some("q-1"), false));
}

#[tokio::test]
async fn the_waiting_list_refuses_past_its_cap_and_keeps_the_input() {
    let mut wired = Wired::generating();
    for index in 0..waiting::CAP {
        assert!(waiting::push(
            &mut wired.app,
            Waiting::Command(format!("/c{index}"))
        ));
    }
    assert!(!waiting::push(
        &mut wired.app,
        Waiting::Command("/late".into())
    ));

    assert!(!wired.submit("/clear"));

    assert_eq!(wired.app.waiting.len(), waiting::CAP);
    assert_eq!(notice_text(&wired.app), Some(waiting::FULL));
}

#[tokio::test]
async fn the_startup_picker_holds_waiting_commands_until_a_session_is_picked() {
    let mut wired = Wired::ready();
    wired.app.session.held_for_picker = true;
    wired
        .app
        .waiting
        .push_back(Waiting::Command("/clear".into()));
    let (config_tx, _config_rx) = tokio::sync::mpsc::channel(1);

    assert!(!waiting::flush(&mut wired.app, &wired.client, &config_tx));
    assert_eq!(waiting::next_command(&wired.app), Some("/clear"));

    wired.app.session.held_for_picker = false;
    assert!(waiting::flush(&mut wired.app, &wired.client, &config_tx));
    assert!(wired.app.waiting.is_empty());
}

#[tokio::test]
async fn esc_names_the_cancelled_command_and_what_the_next_esc_does() {
    let mut wired = Wired::generating();
    wired
        .app
        .waiting
        .push_back(Waiting::Command("/model".into()));
    wired
        .app
        .waiting
        .push_back(Waiting::Command("/config".into()));

    wired.press(KeyCode::Esc);
    assert_eq!(
        notice_text(&wired.app),
        Some("Cancelled /model · Esc again to cancel /config")
    );

    wired.press(KeyCode::Esc);
    assert_eq!(
        notice_text(&wired.app),
        Some("Cancelled /config · Esc again to interrupt")
    );
    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));
}

#[tokio::test]
async fn an_overdue_operation_lets_other_commands_run_and_its_answer_still_applies() {
    use vibe_rs::commands::reply::{self, Reply};
    let mut wired = Wired::ready();
    let op = compacting(&mut wired.app);

    reply::apply(&mut wired.app, &wired.client, op.clone(), Reply::Overdue);

    assert_eq!(gate::busy(&wired.app, false, false), None);
    assert_eq!(gate::shell(&wired.app), Some(Blocker::Operation), "! waits");
    assert_eq!(
        gate::command(&wired.app, "/clear"),
        Some(Blocker::Operation)
    );
    assert!(operation::begin(&mut wired.app, Kind::Clear).is_none());
    let error = "refused".to_owned();
    let status_id = "status".to_owned();
    reply::apply(
        &mut wired.app,
        &wired.client,
        op,
        Reply::CompactError { status_id, error },
    );
    assert!(wired.app.operation.is_none());
}

#[tokio::test]
async fn an_overdue_clear_lets_commands_and_the_sessions_page_run_but_not_shell() {
    use vibe_rs::commands::reply::{self, Reply};
    let mut wired = Wired::ready();
    wired.submit("/clear");
    assert!(!gate::idle(&wired.app));
    let op = wired.app.operation.clone().expect("the clear is in flight");

    reply::apply(&mut wired.app, &wired.client, op, Reply::Overdue);

    assert!(vibe_rs::commands::clear::in_flight(&wired.app));
    assert!(gate::idle(&wired.app));
    assert_eq!(gate::command(&wired.app, "/model"), None);
    assert_eq!(gate::shell(&wired.app), Some(Blocker::Operation));
}

#[tokio::test]
async fn an_overdue_operation_lets_the_busy_state_follow_the_queue() {
    use vibe_rs::commands::reply::{self, Reply};
    let mut wired = Wired::ready();
    let op = compacting(&mut wired.app);
    wired.app.set_status(crate::support::wired::generating());
    mq::follow(&mut wired.app);
    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));

    reply::apply(&mut wired.app, &wired.client, op, Reply::Overdue);
    mq::follow(&mut wired.app);

    assert!(matches!(wired.app.session.status, Status::Ready));
}
