//! The lines `vibe status` and `vibe stop` print.

use vibe_rs::shared_server::hello::{HelloAnswer, HelloFailure, SharedSession};
use vibe_rs::shared_server::registry::SharedServerEntry;
use vibe_rs::shared_server::report::{
    not_taking_connections, refusal, resume_line, server_line, session_line, status_failure_line,
    unanswered_status, uptime,
};

fn entry() -> SharedServerEntry {
    SharedServerEntry {
        pid: 5151,
        build: "3.2.0+r.abc".into(),
        endpoint: "/run/k.sock".into(),
        started_at: Some(1_000),
        lock: "/active/x.lock".into(),
    }
}

#[test]
fn uptime_reads_at_a_glance() {
    assert_eq!(uptime(-5), "0s");
    assert_eq!(uptime(45_999), "45s");
    assert_eq!(uptime(3 * 60_000 + 1), "3m");
    assert_eq!(uptime((2 * 3600 + 5 * 60) * 1000), "2h 05m");
    assert_eq!(uptime((26 * 3600 + 59 * 60) * 1000), "1d 2h");
}

#[test]
fn a_server_line_prefers_what_the_server_answered() {
    let silent = HelloAnswer {
        ok: true,
        ..HelloAnswer::default()
    };
    assert_eq!(
        server_line(&entry(), &silent, 61_000),
        "Shared app server 3.2.0+r.abc (pid 5151), up 1m"
    );
    let answer = HelloAnswer {
        ok: true,
        build: Some("3.2.0+r.def".into()),
        pid: Some(7),
        started_at: Some(0),
        clients: Some(1),
        ..HelloAnswer::default()
    };
    assert_eq!(
        server_line(&entry(), &answer, 10_000),
        "Shared app server 3.2.0+r.def (pid 7), up 10s, 1 client"
    );
    let unknown = SharedServerEntry {
        build: String::new(),
        ..entry()
    };
    assert!(server_line(&unknown, &silent, 0).starts_with("Shared app server of an unknown build"));
}

#[test]
fn a_session_line_shows_what_is_known_and_a_session_no_client_holds() {
    let mut session = SharedSession {
        id: "s1".into(),
        title: Some("Fix it".into()),
        cwd: Some("/w".into()),
        state: "waiting_for_user".into(),
        held: true,
    };
    assert_eq!(session_line(&session), "  waiting_for_user  s1  Fix it  /w");
    session.title = None;
    session.cwd = Some(String::new());
    session.held = false;
    assert_eq!(
        session_line(&session),
        "  waiting_for_user  s1  (no client)"
    );
    assert_eq!(resume_line(&session), "  vibe --resume s1");
}

#[test]
fn a_session_line_drops_control_characters_a_session_may_have_set() {
    let session = SharedSession {
        id: "s\u{1b}1".into(),
        title: Some("\u{1b}]0;pwned\u{7}Fix\u{1b}[2J it".into()),
        cwd: Some("/w\r\n".into()),
        state: "idle".into(),
        held: true,
    };
    assert_eq!(
        session_line(&session),
        "  idle              s1  ]0;pwnedFix[2J it  /w"
    );
    assert_eq!(resume_line(&session), "  vibe --resume s1");
}

#[test]
fn a_refusal_names_the_error_and_its_reason() {
    let answer = HelloAnswer {
        error: Some("not_allowed".into()),
        reason: Some("not_vibe_cli".into()),
        ..HelloAnswer::default()
    };
    assert_eq!(refusal(&answer), "not_allowed: not_vibe_cli");
    assert_eq!(refusal(&HelloAnswer::default()), "refused");
}

#[test]
fn status_offers_force_only_for_a_server_stop_can_signal() {
    let timed_out = unanswered_status(&entry(), &HelloFailure::TimedOut);
    assert!(
        timed_out.ends_with("Run `vibe stop --force` to end it."),
        "{timed_out}"
    );

    let other_user = unanswered_status(&entry(), &HelloFailure::OtherUser(501));
    assert!(!other_user.contains("--force"), "{other_user}");
    assert!(other_user.ends_with("It runs as another user: `vibe stop` does not end it."));
}

#[test]
fn a_pipe_that_stays_busy_reads_as_not_answering_not_as_starting() {
    // A stuck server's last pipe instance is taken by the first hello: the next ones see Busy.
    assert_eq!(
        not_taking_connections(&entry(), &HelloFailure::Busy, STARTING),
        "Shared app server 3.2.0+r.abc (pid 5151) is not answering (every instance of its pipe stayed busy: it takes no connection)."
    );
    let gone = HelloFailure::Io(std::io::ErrorKind::NotFound.into());
    assert_eq!(
        not_taking_connections(&entry(), &gone, STARTING),
        "Shared app server 3.2.0+r.abc (pid 5151) is not taking connections: it is starting or stopping."
    );
    // `vibe status` offers to end it, as for a hello that times out.
    assert_eq!(
        status_failure_line(&entry(), &HelloFailure::Busy, STARTING),
        "Shared app server 3.2.0+r.abc (pid 5151) is not answering (every instance of its pipe stayed busy: it takes no connection). Run `vibe stop --force` to end it."
    );
    assert_eq!(
        status_failure_line(&entry(), &HelloFailure::TimedOut, STARTING),
        unanswered_status(&entry(), &HelloFailure::TimedOut)
    );
    assert_eq!(
        status_failure_line(&entry(), &gone, STARTING),
        not_taking_connections(&entry(), &gone, STARTING)
    );
}

/// Within the spawn deadline of `entry()`'s start.
const STARTING: i64 = 29_000;

#[test]
fn a_server_without_its_socket_long_after_its_start_reads_as_stopping_or_draining() {
    // A server winding down, or a build that removed its socket after an update, days ago.
    let gone = HelloFailure::Io(std::io::ErrorKind::NotFound.into());
    let two_days = 1_000 + (2 * 24 + 3) * 3_600_000;
    assert_eq!(
        status_failure_line(&entry(), &gone, two_days),
        "Shared app server 3.2.0+r.abc (pid 5151), up 2d 3h, is not taking connections: it is \
         stopping, or draining until its clients leave. Its sessions cannot be listed."
    );
    let unknown_start = SharedServerEntry {
        started_at: None,
        ..entry()
    };
    assert!(
        not_taking_connections(&unknown_start, &gone, two_days).ends_with("starting or stopping.")
    );
}

#[test]
fn a_server_line_says_why_the_server_drains() {
    let mut answer = HelloAnswer {
        ok: true,
        started_at: Some(0),
        clients: Some(3),
        draining: Some("install_changed".into()),
        ..HelloAnswer::default()
    };
    assert_eq!(
        server_line(&entry(), &answer, 10_000),
        "Shared app server 3.2.0+r.abc (pid 5151), up 10s, 3 clients, draining after an update: \
         takes no new client, stops once idle"
    );
    answer.draining = Some("a_later_reason".into());
    assert!(server_line(&entry(), &answer, 10_000)
        .ends_with(", 3 clients, draining: takes no new client, stops once idle"));
}
