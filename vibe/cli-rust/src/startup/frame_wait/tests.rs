use std::future::{pending, ready};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use crossterm::event::{Event, KeyCode, KeyEvent, KeyModifiers, MouseEvent, MouseEventKind};
use tokio::sync::mpsc;

use super::{behind_first_frame, hold, Waited, MAX_HELD_INPUT};
use crate::event_loop::QuitReason;
use crate::server::signal::SignalKind;

fn key(code: KeyCode, modifiers: KeyModifiers) -> Event {
    Event::Key(KeyEvent::new(code, modifiers))
}

fn ctrl(c: char) -> Event {
    key(KeyCode::Char(c), KeyModifiers::CONTROL)
}

fn no_signal() -> impl std::future::Future<Output = SignalKind> {
    pending()
}

/// Sets its flag when dropped, so a test sees the wait drop the work.
struct DropFlag(Arc<AtomicBool>);

impl Drop for DropFlag {
    fn drop(&mut self) {
        self.0.store(true, Ordering::SeqCst);
    }
}

#[tokio::test]
async fn the_frame_repaints_while_the_work_is_pending() {
    let (_tx, mut input) = mpsc::channel(8);
    let mut repaints = 0;
    let work = async {
        crate::clock::sleep_real(Duration::from_millis(450)).await;
        7
    };

    let waited = behind_first_frame(work, &mut input, no_signal(), || {
        repaints += 1;
        Ok(())
    })
    .await
    .unwrap();

    assert!(matches!(waited, Waited::Done { value: 7, ref held } if held.is_empty()));
    // One repaint per 100 ms pulse tick: a frozen first frame repaints none.
    assert!(repaints >= 2, "repaints: {repaints}");
}

#[tokio::test]
async fn ctrl_c_quits_at_once_and_drops_the_work() {
    let (tx, mut input) = mpsc::channel(8);
    let dropped = Arc::new(AtomicBool::new(false));
    let flag = DropFlag(dropped.clone());
    let work = async move {
        let _flag = flag;
        pending::<()>().await
    };
    tx.send(key(KeyCode::Char('a'), KeyModifiers::NONE))
        .await
        .unwrap();
    tx.send(ctrl('c')).await.unwrap();

    let waited = behind_first_frame(work, &mut input, no_signal(), || Ok(()))
        .await
        .unwrap();

    assert!(matches!(waited, Waited::Quit(QuitReason::User)));
    assert!(dropped.load(Ordering::SeqCst));
}

#[tokio::test]
async fn a_shutdown_signal_quits_before_the_work_answers() {
    let (_tx, mut input) = mpsc::channel::<Event>(8);

    let waited = behind_first_frame(ready(()), &mut input, ready(SignalKind::Terminate), || {
        Ok(())
    })
    .await
    .unwrap();

    assert!(matches!(
        waited,
        Waited::Quit(QuitReason::Signal(SignalKind::Terminate))
    ));
}

#[tokio::test]
async fn other_input_is_held_for_the_loop_in_order() {
    let (tx, mut input) = mpsc::channel(8);
    let typed = vec![
        key(KeyCode::Char('h'), KeyModifiers::NONE),
        Event::Resize(100, 30),
        ctrl('d'),
        key(
            KeyCode::Char('C'),
            KeyModifiers::CONTROL | KeyModifiers::SHIFT,
        ),
    ];
    for event in typed.clone() {
        tx.send(event).await.unwrap();
    }
    let work = async {
        crate::clock::sleep_real(Duration::from_millis(50)).await;
        "connected"
    };

    let waited = behind_first_frame(work, &mut input, no_signal(), || Ok(()))
        .await
        .unwrap();

    match waited {
        Waited::Done { value, held } => {
            assert_eq!(value, "connected");
            assert_eq!(held, typed);
        }
        Waited::Quit(reason) => panic!("quit: {reason:?}"),
    }
}

#[tokio::test]
async fn a_closed_input_still_waits_for_the_work() {
    let (tx, mut input) = mpsc::channel::<Event>(8);
    drop(tx);
    let work = async {
        crate::clock::sleep_real(Duration::from_millis(50)).await;
        1
    };

    let waited = behind_first_frame(work, &mut input, no_signal(), || Ok(()))
        .await
        .unwrap();

    assert!(matches!(waited, Waited::Done { value: 1, .. }));
}

#[tokio::test]
async fn a_failed_repaint_ends_the_wait_with_its_error() {
    let (_tx, mut input) = mpsc::channel::<Event>(8);

    let waited = behind_first_frame(pending::<()>(), &mut input, no_signal(), || {
        Err(std::io::Error::other("terminal gone"))
    })
    .await;

    assert_eq!(
        waited.err().map(|e| e.to_string()).as_deref(),
        Some("terminal gone")
    );
}

fn moved(column: u16) -> Event {
    Event::Mouse(MouseEvent {
        kind: MouseEventKind::Moved,
        column,
        row: 1,
        modifiers: KeyModifiers::NONE,
    })
}

#[test]
fn a_full_backlog_of_pointer_motion_makes_room_for_typed_text() {
    let mut held = Vec::new();
    for column in 0..MAX_HELD_INPUT as u16 {
        hold(&mut held, moved(column));
    }
    let typed = key(KeyCode::Char('h'), KeyModifiers::NONE);

    hold(&mut held, typed.clone());
    hold(&mut held, moved(999));

    assert_eq!(held.len(), MAX_HELD_INPUT);
    assert_eq!(held.first(), Some(&moved(2)));
    assert_eq!(held.iter().filter(|event| **event == typed).count(), 1);
    assert_eq!(held.last(), Some(&moved(999)));
}

#[test]
fn a_full_backlog_keeps_a_held_resize_and_evicts_pointer_motion_instead() {
    let mut held = vec![Event::Resize(100, 30)];
    for column in 0..(MAX_HELD_INPUT - 1) as u16 {
        hold(&mut held, moved(column));
    }

    hold(&mut held, moved(999));

    assert_eq!(held.len(), MAX_HELD_INPUT);
    assert_eq!(held.first(), Some(&Event::Resize(100, 30)));
    assert_eq!(held.get(1), Some(&moved(1)));
}

#[test]
fn a_full_backlog_of_text_drops_the_newest_input() {
    let first = key(KeyCode::Char('a'), KeyModifiers::NONE);
    let mut held = vec![first.clone(); MAX_HELD_INPUT];

    hold(&mut held, moved(1));
    hold(&mut held, key(KeyCode::Char('z'), KeyModifiers::NONE));

    assert_eq!(held, vec![first; MAX_HELD_INPUT]);
}
