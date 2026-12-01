//! A turn the server starts on its own (a fired loop) is interruptible with Esc.

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::app::Status;
use vibe_rs::server::notification;

use crate::support::wired::Wired;

#[tokio::test]
async fn escape_interrupts_a_turn_the_client_never_submitted() {
    let mut wired = Wired::ready();

    wired.notify(
        notification::TURN_STARTED,
        json!({"sessionId": "session", "turn": {
            "id": "scheduled-turn", "sessionId": "session", "status": "in_progress",
        }}),
    );
    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));
    assert!(
        wired.app.queue.items.is_empty(),
        "nothing was submitted by the client"
    );

    assert!(!wired.press(KeyCode::Esc));
    assert!(matches!(wired.app.session.status, Status::Ready));
    let frame = wired.next_frame().await;
    assert_eq!(frame["method"], "turn/interrupt");
    assert_eq!(frame["params"]["sessionId"], "session");
    assert_eq!(frame["params"]["expectedTurnId"], "scheduled-turn");
}
