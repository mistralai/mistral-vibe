//! A `/retry` running ahead of a paused queue leaves it to the user: Enter and new prompts still release it.

use vibe_rs::app::{App, Status};

use crate::common::entries::user;
use crate::support::wired::Wired;
use crate::support::{queued, redraw, rows};

const HELD_ID: &str = "held";
const RESUME: &str = "session/turn/queue/resume";

/// An idle session whose last turn was interrupted, with a prompt held in the paused queue.
fn paused_session() -> Wired {
    let mut wired = Wired::ready();
    let app = &mut wired.app;
    app.session.can_retry = true;
    app.view.transcript.add(
        &user(HELD_ID, "held prompt")
            .completed()
            .local()
            .set("pending", true)
            .wrapped(),
    );
    wired.app.queue.items.push(queued(HELD_ID, "held prompt"));
    wired.app.queue.paused = true;
    wired
}

fn header(app: &mut App) -> String {
    rows(&redraw(app))
        .into_iter()
        .find(|row| row.contains("» Queued"))
        .expect("the queue header is drawn")
}

/// The paused session with `/retry` sent and its frames drained.
async fn retrying() -> Wired {
    let mut wired = paused_session();
    assert!(!wired.submit("/retry"));
    let sent = wired.sent_methods().await;
    assert!(sent.contains(&"turn/start".to_owned()));
    assert!(
        !sent.contains(&RESUME.to_owned()),
        "the retry alone keeps it held"
    );
    assert!(matches!(
        wired.app.session.status,
        Status::Generating { .. }
    ));
    wired
}

#[tokio::test]
async fn an_empty_enter_during_the_retry_releases_the_queue() {
    let mut wired = retrying().await;

    assert!(header(&mut wired.app).contains("Enter to send · ↑ to edit"));
    assert!(!wired.submit(""));

    assert!(wired.sent_methods().await.contains(&RESUME.to_owned()));
    assert!(!wired.app.queue.paused);
}

#[tokio::test]
async fn a_prompt_typed_during_the_retry_releases_the_queue() {
    let mut wired = retrying().await;

    assert!(!wired.submit("follow-up"));

    assert!(wired.sent_methods().await.contains(&RESUME.to_owned()));
    assert_eq!(wired.app.queue.len(), 2);
    assert!(!wired.app.queue.paused);
}
