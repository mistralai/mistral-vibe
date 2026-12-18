//! `connection/resync`: read the held session again, hold its events until the read answers, then
//! drop the ones the read covers. Driven over a stream, with the event loop's retry of a held one.

use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{
    AsyncBufReadExt, AsyncWriteExt, BufReader, DuplexStream, Lines, ReadHalf, WriteHalf,
};
use tokio::sync::mpsc;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::{compact_queue, CommandEvent};
use vibe_rs::event_handler::apply_notification;
use vibe_rs::server::{Client, Notification};
use vibe_rs::ui_event::UiEvent;

use crate::feedback_support::notice_text;
use crate::support::{message, messages};

const SESSION: &str = "s";

/// The CLI over a stream, and the server end the test writes.
struct Harness {
    app: App,
    client: Arc<Client>,
    notifications: mpsc::Receiver<Notification>,
    events: mpsc::Receiver<UiEvent>,
    _commands: mpsc::Receiver<CommandEvent>,
    /// A notification the reducer held, retried as the event loop does.
    held: Option<Notification>,
    requests: Lines<BufReader<ReadHalf<DuplexStream>>>,
    /// The method of each request the server end read, in order.
    seen: Vec<String>,
    server: WriteHalf<DuplexStream>,
}

impl Harness {
    fn new(status: Status) -> Self {
        let (ours, theirs) = tokio::io::duplex(1 << 20);
        let (client, notifications, _crash) = Client::over_stream(ours);
        let (read, server) = tokio::io::split(theirs);
        let (events_tx, events) = mpsc::channel(16);
        let (commands_tx, commands) = mpsc::channel(16);
        let mut app = App::default();
        app.session.session_id = Some(SESSION.into());
        app.session.status = status;
        app.events = Some(events_tx);
        app.command_tx = Some(commands_tx);
        app.view
            .transcript
            .add(&json!({"entry": message("m1", "user", "one")}));
        Self {
            app,
            client: Arc::new(client),
            notifications,
            events,
            _commands: commands,
            held: None,
            requests: BufReader::new(read).lines(),
            seen: Vec::new(),
            server,
        }
    }

    async fn send(&mut self, frame: Value) {
        let line = format!("{frame}\n");
        self.server.write_all(line.as_bytes()).await.unwrap();
    }

    async fn notify(&mut self, method: &str, params: Value) {
        self.send(json!({"jsonrpc": "2.0", "method": method, "params": params}))
            .await;
    }

    async fn added(&mut self, event_id: u64, id: &str, text: &str) {
        let params = json!({"sessionId": SESSION, "eventId": event_id, "entry": message(id, "assistant", text)});
        self.notify("history/entryAdded", params).await;
    }

    /// The next request of `method`; others (artifacts, leases) are answered with `null`.
    async fn request(&mut self, method: &str) -> Value {
        loop {
            let line = tokio::time::timeout(Duration::from_secs(5), self.requests.next_line())
                .await
                .unwrap_or_else(|_| panic!("no {method} request"))
                .unwrap()
                .expect("the client is connected");
            let request: Value = serde_json::from_str(&line).unwrap();
            self.seen
                .push(request["method"].as_str().unwrap_or_default().to_owned());
            if request["method"] == method {
                return request;
            }
            if let Some(id) = request.get("id") {
                self.send(json!({"jsonrpc": "2.0", "id": id, "result": null}))
                    .await;
            }
        }
    }

    /// Answer every request with `null` until none comes for a while.
    async fn settle_requests(&mut self) {
        while let Ok(line) =
            tokio::time::timeout(Duration::from_millis(300), self.requests.next_line()).await
        {
            let request: Value = serde_json::from_str(&line.unwrap().unwrap()).unwrap();
            self.seen
                .push(request["method"].as_str().unwrap_or_default().to_owned());
            if let Some(id) = request.get("id") {
                self.send(json!({"jsonrpc": "2.0", "id": id, "result": null}))
                    .await;
            }
            self.pump().await;
        }
    }

    async fn answer(&mut self, request: &Value, result: Value) {
        self.send(json!({"jsonrpc": "2.0", "id": request["id"], "result": result}))
            .await;
    }

    async fn fail(&mut self, request: &Value) {
        let error = json!({"code": -32603, "message": "read failed"});
        self.send(json!({"jsonrpc": "2.0", "id": request["id"], "error": error}))
            .await;
    }

    /// Run the event loop until nothing moves: notifications first, the way they can arrive
    /// ahead of an answer that comes back on the UI channel.
    async fn pump(&mut self) {
        for _ in 0..20 {
            tokio::time::sleep(Duration::from_millis(20)).await;
            if let Some(held) = self.held.take() {
                if !apply_notification(&mut self.app, &self.client, &held) {
                    self.held = Some(held);
                }
            }
            while self.held.is_none() {
                let Ok(notification) = self.notifications.try_recv() else {
                    break;
                };
                if !apply_notification(&mut self.app, &self.client, &notification) {
                    self.held = Some(notification);
                }
            }
            while let Ok(event) = self.events.try_recv() {
                vibe_rs::ui_event::apply(&mut self.app, &self.client, event);
            }
        }
    }

    /// Answer the resync's session read with an empty page; the runtime read follows it.
    async fn catch_up(&mut self) {
        let read = self.request("session/read").await;
        self.answer(&read, state(1, Vec::new())).await;
        self.pump().await;
    }

    fn texts(&self) -> Vec<String> {
        messages(&self.app)
            .into_iter()
            .map(|(_, text)| text)
            .collect()
    }
}

fn state(event_id: u64, history: Vec<Value>) -> Value {
    json!({"state": {"eventId": event_id, "session": {"id": SESSION}, "history": history}})
}

#[tokio::test(flavor = "current_thread")]
async fn a_resync_reads_the_session_again_and_drops_what_the_read_covers() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    assert_eq!(read["params"]["sessionId"], SESSION);
    // Sent before the read: the read covers it.
    cli.added(7, "m2", "two").await;
    let history = vec![
        message("m1", "user", "one"),
        message("m2", "assistant", "two"),
        message("m3", "assistant", "three"),
    ];
    cli.answer(&read, state(8, history)).await;
    // Behind the answer on the wire: one the read covers, then a new one.
    cli.added(8, "m3", "three").await;
    cli.added(9, "m4", "four").await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["one", "two", "three", "four"]);
}

#[tokio::test(flavor = "current_thread")]
async fn an_open_child_view_stays_and_reads_its_child_again() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.subagents.status_list_enabled = true;
    cli.app.subagents.viewed_subagent_id = Some("child".into());
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["childSessions"] = json!([{"id": "child", "name": "child",
        "agentType": "generic", "status": {"type": "running"}, "createdAt": 1, "updatedAt": 1}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert_eq!(
        cli.app.subagents.viewed_subagent_id.as_deref(),
        Some("child")
    );
    assert!(
        cli.app.subagents.refresh_at.is_some(),
        "the child is read again"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_turn_that_ended_during_the_pause_leaves_the_session_ready() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    cli.app.set_active_turn(Some("t1".into()));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    cli.answer(&read, state(3, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    assert!(matches!(cli.app.session.status, Status::Ready));
    assert_eq!(cli.app.session.active_turn_id, None);
}

#[tokio::test(flavor = "current_thread")]
async fn a_prompt_whose_turn_ran_within_the_pause_leaves_the_session_ready() {
    // Busy from the send, before any `turn/started` gave the turn an id.
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    cli.answer(&read, state(3, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    assert!(matches!(cli.app.session.status, Status::Ready));
}

#[tokio::test(flavor = "current_thread")]
async fn a_turn_start_the_read_already_covers_is_not_replayed() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    // Started and finished while events were dropped: only its start reaches this client.
    let turn = json!({"id": "t9", "status": "running"});
    cli.notify(
        "turn/started",
        json!({"sessionId": SESSION, "eventId": 6, "turn": turn}),
    )
    .await;
    cli.answer(&read, state(8, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    assert!(matches!(cli.app.session.status, Status::Ready));
    assert_eq!(cli.app.session.active_turn_id, None);
}

#[tokio::test(flavor = "current_thread")]
async fn a_shell_command_answered_during_the_pause_ends_on_the_read() {
    let mut cli = Harness::new(Status::Ready);
    // `!` ran while events were dropped: its answer came, its final entry did not.
    cli.app.session.shell_operation_id = Some("op".into());
    cli.app.session.shell_rpc_completed = true;
    cli.app.view.command_loading = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let shell = crate::common::entries::effect("op", "shell", "completed").json();
    cli.answer(&read, state(9, vec![shell])).await;
    cli.pump().await;
    assert_eq!(cli.app.session.shell_operation_id, None);
    assert!(!cli.app.view.command_loading);
}

#[tokio::test(flavor = "current_thread")]
async fn a_shell_command_older_than_the_read_page_ends_on_the_read() {
    let mut cli = Harness::new(Status::Ready);
    // `!` was answered during the pause, and the session went on past the read's history page.
    cli.app.session.shell_operation_id = Some("op".into());
    cli.app.session.shell_rpc_completed = true;
    cli.app.view.command_loading = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    cli.answer(&read, state(9, vec![message("m1", "user", "later")]))
        .await;
    cli.pump().await;
    assert_eq!(cli.app.session.shell_operation_id, None);
    assert!(!cli.app.view.command_loading);
}

#[tokio::test(flavor = "current_thread")]
async fn a_shell_command_still_running_in_the_read_keeps_its_loader() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.session.shell_operation_id = Some("op".into());
    cli.app.session.shell_rpc_completed = true;
    cli.app.view.command_loading = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let shell = crate::common::entries::effect("op", "shell", "running").json();
    cli.answer(&read, state(9, vec![shell])).await;
    cli.pump().await;
    assert_eq!(cli.app.session.shell_operation_id.as_deref(), Some("op"));
    assert!(cli.app.view.command_loading);
}

#[tokio::test(flavor = "current_thread")]
async fn a_shell_command_final_entry_kept_beside_the_read_reports_its_outcome() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.terminal_notifier.configure(true, true);
    cli.app.terminal_notifier.enable_program_reports(true);
    // Answered during the pause; its final entry is newer than the read, so not in it.
    cli.app.session.shell_operation_id = Some("op".into());
    cli.app.session.shell_rpc_completed = true;
    cli.app.view.command_loading = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let shell = crate::common::entries::effect("op", "shell", "failed").json();
    cli.notify(
        "history/entryAdded",
        json!({"sessionId": SESSION, "eventId": 10, "entry": shell}),
    )
    .await;
    cli.pump().await;
    cli.answer(&read, state(9, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    assert_eq!(cli.app.session.shell_operation_id, None);
    assert!(!cli.app.view.command_loading);
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut cli.app),
        Some(vibe_rs::program_status::encode_report(
            vibe_rs::program_status::ProgramState::Error,
            "Shell command failed",
        ))
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_shell_command_running_at_the_read_ends_on_its_answer() {
    let mut cli = Harness::new(Status::Ready);
    // The server reads only recorded entries: the running `!` is not in the read, and its later
    // updates patch an entry no row holds.
    cli.app.session.shell_operation_id = Some("op".into());
    cli.app.view.command_loading = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    cli.answer(&read, state(9, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    assert!(cli.app.view.command_loading);
    vibe_rs::program_status::shell_completed(&mut cli.app, "op", false);
    assert_eq!(cli.app.session.shell_operation_id, None);
    assert!(!cli.app.view.command_loading);
}

#[tokio::test(flavor = "current_thread")]
async fn the_lease_watch_is_subscribed_again() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.sessions_page.subscribed = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let subscribe = cli.request("session/lease/subscribe").await;
    cli.answer(&subscribe, json!({"held": []})).await;
}

#[tokio::test(flavor = "current_thread")]
async fn a_failed_read_is_tried_once_more_then_events_apply_again() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    cli.fail(&first).await;
    cli.pump().await;
    let second = cli.request("session/read").await;
    cli.added(5, "m2", "two").await;
    cli.fail(&second).await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["one", "two"], "held, then applied");
}

#[tokio::test(flavor = "current_thread")]
async fn only_the_latest_read_lands_after_two_resyncs() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let older = cli.request("session/read").await;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let newer = cli.request("session/read").await;
    cli.answer(&older, state(4, vec![message("old", "assistant", "older")]))
        .await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["one"], "the older answer is left alone");
    cli.answer(&newer, state(6, vec![message("new", "assistant", "newer")]))
        .await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["newer"]);
}

#[tokio::test(flavor = "current_thread")]
async fn a_resync_during_startup_runs_once_ready() {
    let mut cli = Harness::new(Status::Starting);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.added(5, "m2", "two").await;
    cli.pump().await;
    cli.app.session.status = Status::Ready;
    let started = serde_json::from_value(state(9, Vec::new())["state"].clone()).unwrap();
    vibe_rs::resync::started(&mut cli.app, &cli.client, &started, Vec::new());
    let read = cli.request("session/read").await;
    assert_eq!(read["params"]["sessionId"], SESSION);
    // The events kept during startup wait behind that read, past which they apply.
    assert_eq!(cli.texts(), ["one"]);
    cli.answer(&read, state(4, Vec::new())).await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["two"]);
}

fn artifact(id: &str, number: u64) -> Value {
    json!({
        "id": id,
        "sessionId": SESSION,
        "kind": "pull_request",
        "provider": "github",
        "externalKey": format!("github.com/o/r/pull/{number}"),
        "externalUrl": format!("https://github.com/o/r/pull/{number}"),
        "discoveredAt": "2026-10-18T11:00:00+00:00",
        "details": {"pullRequestNumber": number, "state": "open"},
    })
}

#[tokio::test(flavor = "current_thread")]
async fn artifact_events_apply_after_the_read_whatever_their_id() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    // Numbered apart from the session's events: far below the read's id.
    let params = json!({"sessionId": SESSION, "eventId": 1, "artifact": artifact("a1", 1)});
    cli.notify("artifacts/created", params).await;
    cli.pump().await;
    assert!(cli.app.session.artifacts.is_empty(), "held during the read");
    cli.answer(&read, state(500, vec![message("m1", "user", "one")]))
        .await;
    let params = json!({"sessionId": SESSION, "eventId": 2, "artifact": artifact("a2", 2)});
    cli.notify("artifacts/created", params).await;
    cli.pump().await;
    let mut ids: Vec<_> = cli
        .app
        .session
        .artifacts
        .iter()
        .map(|a| a.id.clone())
        .collect();
    ids.sort();
    assert_eq!(ids, ["a1", "a2"]);
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_read_that_never_answers_is_tried_once_more_then_given_up() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let _first = cli.request("session/read").await;
    cli.added(5, "m2", "two").await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["one"]);
    tokio::time::sleep(vibe_rs::resync::READ_TIMEOUT).await;
    cli.pump().await;
    let _second = cli.request("session/read").await;
    assert_eq!(cli.texts(), ["one"], "still held during the second read");
    tokio::time::sleep(vibe_rs::resync::READ_TIMEOUT).await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["one", "two"], "released after the last read");
}

/// Send `events` session events with ids `first..` while the CLI drains them, the way the event
/// loop does: each one is taken, none refused.
async fn burst(cli: &mut Harness, first: u64, events: u64, text: &str) {
    let Harness {
        app,
        client,
        notifications,
        server,
        ..
    } = cli;
    let write = async {
        for id in first..first + events {
            let entry = message(&format!("e{id}"), "assistant", text);
            let params = json!({"sessionId": SESSION, "eventId": id, "entry": entry});
            let frame = json!({"jsonrpc": "2.0", "method": "history/entryAdded", "params": params});
            server
                .write_all(format!("{frame}\n").as_bytes())
                .await
                .unwrap();
        }
    };
    let drain = async {
        for _ in 0..events {
            let notification = notifications.recv().await.expect("the stream stays up");
            assert!(
                apply_notification(app, client, &notification),
                "kept aside, not refused"
            );
        }
    };
    tokio::time::timeout(Duration::from_secs(30), async {
        tokio::join!(write, drain)
    })
    .await
    .expect("the stream kept draining");
}

#[tokio::test(flavor = "current_thread")]
async fn a_large_burst_behind_the_read_keeps_the_stream_draining() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    // 900 x 16 KiB: over the reader's 8 MiB backlog, and over the bytes kept behind one read.
    burst(&mut cli, 1, 900, &"x".repeat(16 * 1024)).await;
    // Past the bytes cap the kept events are let go: the read's answer is set aside and the
    // session is read again.
    cli.answer(&first, state(10, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let second = cli.request("session/read").await;
    let history = vec![
        message("m1", "user", "one"),
        message("m2", "assistant", "all"),
    ];
    cli.answer(&second, state(900, history)).await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["one", "all"]);
}

#[tokio::test(flavor = "current_thread")]
async fn too_many_events_behind_the_read_read_the_session_again() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    cli.app.set_active_turn(Some("t1".into()));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    // The turn ended during the pause; then more events than one read keeps aside.
    let events = vibe_rs::resync::MAX_HELD as u64 + 10;
    burst(&mut cli, 1, events, "tick").await;
    // Some were let go: the first read's answer is set aside, the session is read again.
    cli.answer(&first, state(5, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let second = cli.request("session/read").await;
    let history = vec![
        message("m1", "user", "one"),
        message("gap", "assistant", "missed during the pause"),
    ];
    cli.answer(&second, state(events, history)).await;
    cli.pump().await;
    assert!(matches!(cli.app.session.status, Status::Ready));
    assert_eq!(cli.app.session.active_turn_id, None);
    assert_eq!(cli.texts(), ["one", "missed during the pause"]);
}

#[tokio::test(flavor = "current_thread")]
async fn an_approval_sent_again_after_the_resync_shows_once() {
    let mut cli = Harness::new(Status::Ready);
    let callback =
        json!({"callbackId": "c1", "sessionId": SESSION, "detail": {"kind": "approval"}});
    let call = json!({"sessionId": SESSION, "callback": callback});
    cli.notify("callback/call", call.clone()).await;
    cli.pump().await;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    // The server sends open callbacks again after the resync line.
    cli.notify("callback/call", call).await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["activeCallbacks"] = json!([callback]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    let shown = cli.app.approval.pending_len() + usize::from(cli.app.approval.active.is_some());
    assert_eq!(shown, 1);
}

#[tokio::test(flavor = "current_thread")]
async fn callbacks_and_warnings_apply_while_the_read_is_pending() {
    let mut cli = Harness::new(Status::Ready);
    vibe_rs::notices::close_startup(&mut cli.app);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let _read = cli.request("session/read").await;
    cli.added(5, "m2", "two").await;
    let callback =
        json!({"callbackId": "c1", "sessionId": SESSION, "detail": {"kind": "approval"}});
    cli.notify(
        "callback/call",
        json!({"sessionId": SESSION, "callback": callback}),
    )
    .await;
    let warning = json!({"warning": {"message": "disk almost full"}});
    cli.notify("warning", warning).await;
    cli.pump().await;
    assert!(
        cli.app.approval.active.is_some(),
        "the approval shows at once"
    );
    assert_eq!(cli.texts(), ["one", "disk almost full"]);
    // The read's `retrying` covers this compatibility notice.
    let retrying = Notification {
        method: "turn/retrying".into(),
        params: json!({"sessionId": SESSION}),
    };
    assert!(vibe_rs::resync::intercept(
        &mut cli.app,
        &cli.client,
        &retrying
    ));
}

#[tokio::test(flavor = "current_thread")]
async fn child_events_wait_for_the_read_then_apply() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let child = json!({"id": "child", "name": "child", "agentType": "generic",
        "status": {"type": "running"}, "createdAt": 1, "updatedAt": 2});
    let params = json!({"sessionId": SESSION, "eventId": 9, "childSession": child});
    cli.notify("session/childSessionUpdated", params).await;
    cli.pump().await;
    assert!(
        cli.app.subagents.sessions.is_empty(),
        "held during the read"
    );
    cli.answer(&read, state(8, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let ids: Vec<_> = cli
        .app
        .subagents
        .sessions
        .iter()
        .map(|s| s.id.as_str())
        .collect();
    assert_eq!(ids, ["child"], "applied over the read's state");
}

#[tokio::test(flavor = "current_thread")]
async fn a_session_switch_during_the_read_reads_the_new_session() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    cli.app.session.session_id = Some("other".into());
    cli.answer(&read, state(4, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let again = cli.request("session/read").await;
    assert_eq!(again["params"]["sessionId"], "other");
}

#[tokio::test(flavor = "current_thread")]
async fn a_session_switch_during_the_read_reads_the_new_session_at_its_next_event() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let _first = cli.request("session/read").await;
    cli.app.session.session_id = Some("other".into());
    let params =
        json!({"sessionId": "other", "eventId": 1, "entry": message("o1", "assistant", "hi")});
    cli.notify("history/entryAdded", params).await;
    cli.pump().await;
    // The first read never answered: the new session is read at once.
    let again = cli.request("session/read").await;
    assert_eq!(again["params"]["sessionId"], "other");
}

#[tokio::test(flavor = "current_thread")]
async fn events_of_the_old_session_kept_during_a_switch_never_reach_the_new_one() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let _first = cli.request("session/read").await;
    // Kept aside behind the first read, then the user moves to another session.
    cli.added(7, "m2", "stale").await;
    cli.pump().await;
    cli.app.session.session_id = Some("other".into());
    let params =
        json!({"sessionId": "other", "eventId": 1, "entry": message("o1", "assistant", "hi")});
    cli.notify("history/entryAdded", params).await;
    cli.pump().await;
    let again = cli.request("session/read").await;
    let answer = json!({"state": {
        "eventId": 1,
        "session": {"id": "other"},
        "history": [message("o1", "assistant", "hi")],
    }});
    cli.answer(&again, answer).await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["hi"]);
}

#[tokio::test(flavor = "current_thread")]
async fn a_running_user_turn_stays_the_users_after_the_resync() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    assert!(
        read["params"].get("turns").is_none(),
        "the read brings the turns"
    );
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["session"]["status"] = json!({"activeTurnId": "t1"});
    answer["state"]["session"]["goal"] = json!({
        "goalId": "g1", "revision": 1, "objectiveRevision": 1, "objective": "Ship it",
        "status": "active", "tokenBudget": 50000, "tokensUsed": 0, "timeUsedSeconds": 0,
    });
    answer["state"]["turns"] = json!([{"id": "t1", "status": "in_progress", "queueItemId": "q1"}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(
        !vibe_rs::goal::quiet_turn_end(&cli.app),
        "the user's turn still tells them it ended"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_lease_update_before_a_failed_renewal_does_not_override_the_next_snapshot() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.sessions_page.subscribed = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let subscribe = cli.request("session/lease/subscribe").await;
    let taken = json!({"sessionId": "elsewhere", "leaseHolder": {"processId": 4242}});
    cli.notify("session/lease/updated", taken).await;
    cli.pump().await;
    cli.fail(&subscribe).await;
    cli.pump().await;
    // The next page load watches again; its snapshot, sent after that update, has it released.
    vibe_rs::sessions_page::open(
        &mut cli.app,
        &cli.client,
        vibe_rs::sessions_page::Trigger::SessionsCommand,
    );
    let again = cli.request("session/lease/subscribe").await;
    cli.answer(&again, json!({"held": []})).await;
    cli.pump().await;
    assert!(cli.app.sessions_page.locked.is_empty());
}

#[tokio::test(flavor = "current_thread")]
async fn a_page_load_after_an_ended_watch_and_a_failed_renewal_shows_its_snapshot() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.sessions_page.subscribed = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let subscribe = cli.request("session/lease/subscribe").await;
    cli.notify("session/lease/ended", json!({})).await;
    cli.pump().await;
    cli.fail(&subscribe).await;
    cli.pump().await;
    vibe_rs::sessions_page::open(
        &mut cli.app,
        &cli.client,
        vibe_rs::sessions_page::Trigger::SessionsCommand,
    );
    let again = cli.request("session/lease/subscribe").await;
    let held = json!({"held": [{"sessionId": "elsewhere", "leaseHolder": {"processId": 4242}}]});
    cli.answer(&again, held).await;
    cli.pump().await;
    let locked: Vec<_> = cli.app.sessions_page.locked.keys().cloned().collect();
    assert_eq!(locked, ["elsewhere"]);
}

#[tokio::test(flavor = "current_thread")]
async fn a_failed_lease_renewal_keeps_the_known_locks() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.sessions_page.subscribed = true;
    cli.app.sessions_page.locked.insert("held".into(), None);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let subscribe = cli.request("session/lease/subscribe").await;
    cli.fail(&subscribe).await;
    cli.pump().await;
    assert!(cli.app.sessions_page.locked.contains_key("held"));
    // The next page load watches again, and its answer replaces the kept locks.
    vibe_rs::sessions_page::open(
        &mut cli.app,
        &cli.client,
        vibe_rs::sessions_page::Trigger::SessionsCommand,
    );
    let again = cli.request("session/lease/subscribe").await;
    let held = json!({"held": [{"sessionId": "elsewhere", "leaseHolder": {"processId": 4242}}]});
    cli.answer(&again, held).await;
    cli.pump().await;
    let locked: Vec<_> = cli.app.sessions_page.locked.keys().cloned().collect();
    assert_eq!(locked, ["elsewhere"]);
}

#[tokio::test(flavor = "current_thread")]
async fn a_lease_answer_a_later_resync_replaced_is_dropped() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.sessions_page.subscribed = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let older = cli.request("session/lease/subscribe").await;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let newer = cli.request("session/lease/subscribe").await;
    cli.answer(&newer, json!({"held": []})).await;
    cli.pump().await;
    let stale = json!({"held": [{"sessionId": "released", "leaseHolder": {"processId": 4242}}]});
    cli.answer(&older, stale).await;
    cli.pump().await;
    assert!(
        cli.app.sessions_page.locked.is_empty(),
        "the older answer is left alone"
    );
    assert!(cli.app.sessions_page.subscribed);
}

#[tokio::test(flavor = "current_thread")]
async fn a_resync_during_startup_renews_the_lease_watch_at_once() {
    let mut cli = Harness::new(Status::Starting);
    cli.app.sessions_page.subscribed = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let subscribe = cli.request("session/lease/subscribe").await;
    cli.answer(&subscribe, json!({"held": []})).await;
}

#[tokio::test(flavor = "current_thread")]
async fn a_resync_does_not_bring_back_a_dismissed_goal_prompt() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["session"]["goal"] = json!({
        "goalId": "g1", "revision": 1, "objectiveRevision": 1, "objective": "Ship it",
        "status": "paused", "statusReason": "suspended", "tokenBudget": 50000,
        "tokensUsed": 0, "timeUsedSeconds": 0,
    });
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(cli.app.goal.goal.is_some());
    assert!(!cli.app.goal.resume_prompt);
}

#[tokio::test(flavor = "current_thread")]
async fn bursts_past_the_cap_behind_two_reads_lose_nothing() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    cli.app.set_active_turn(Some("t1".into()));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    let events = vibe_rs::resync::MAX_HELD as u64 + 1;
    // Let go behind the first read: only a later read covers them.
    burst(&mut cli, 1, events, "tick").await;
    cli.answer(&first, state(3, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let second = cli.request("session/read").await;
    // Past the cap again behind the second read: a third read follows.
    burst(&mut cli, events + 1, events, "tock").await;
    cli.answer(&second, state(5, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let third = cli.request("session/read").await;
    // The turn ended in the middle of the first burst.
    let history = vec![
        message("m1", "user", "one"),
        message("gap", "assistant", "missed during the pause"),
    ];
    cli.answer(&third, state(2 * events, history)).await;
    cli.pump().await;
    assert!(matches!(cli.app.session.status, Status::Ready));
    assert_eq!(cli.texts(), ["one", "missed during the pause"]);
}

#[tokio::test(flavor = "current_thread")]
async fn events_after_the_cap_apply_when_the_read_again_fails() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    let events = vibe_rs::resync::MAX_HELD as u64 + 1;
    burst(&mut cli, 1, events, "tick").await;
    // Kept behind the first read after the cap let the others go.
    cli.added(events + 1, "m2", "after the cap").await;
    cli.pump().await;
    cli.answer(&first, state(3, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let second = cli.request("session/read").await;
    cli.fail(&second).await;
    cli.pump().await;
    let third = cli.request("session/read").await;
    cli.fail(&third).await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["one", "after the cap"]);
}

#[tokio::test(flavor = "current_thread")]
async fn a_retry_after_events_past_the_cap_lists_the_artifacts_again() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    burst(&mut cli, 1, vibe_rs::resync::MAX_HELD as u64 + 1, "tick").await;
    cli.fail(&first).await;
    cli.pump().await;
    cli.settle_requests().await;
    let lists = cli.seen.iter().filter(|m| *m == "artifacts/list").count();
    assert_eq!(lists, 2, "listed with the first read, then with the retry");
}

#[tokio::test(flavor = "current_thread")]
async fn giving_up_after_events_past_the_cap_lists_the_artifacts_again() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    cli.fail(&first).await;
    cli.pump().await;
    let second = cli.request("session/read").await;
    burst(&mut cli, 1, vibe_rs::resync::MAX_HELD as u64 + 1, "tick").await;
    cli.fail(&second).await;
    cli.pump().await;
    cli.settle_requests().await;
    let lists = cli.seen.iter().filter(|m| *m == "artifacts/list").count();
    assert_eq!(lists, 2, "listed with the first read, then on giving up");
}

#[tokio::test(flavor = "current_thread")]
async fn a_turn_that_failed_during_the_pause_offers_retry() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    cli.app.set_active_turn(Some("t1".into()));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["turns"] = json!([{"id": "t1", "status": "failed", "error": {"code": "backend_error", "message": "boom"}}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(cli.app.session.can_retry);
    assert!(
        cli.texts().iter().any(|text| text.contains("boom")),
        "the failure row is shown"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn an_interrupt_whose_turn_failed_during_the_pause_gives_up_its_take_back() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    // Esc armed a take-back and stopped tracking the turn; its completion was among the
    // dropped events.
    cli.app.session.taking_back = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["turns"] = json!([{"id": "t1", "status": "failed", "error": {"code": "backend_error", "message": "boom"}}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(!cli.app.session.taking_back);
    assert!(cli.app.session.can_retry);
}

#[tokio::test(flavor = "current_thread")]
async fn an_interrupt_whose_turn_ended_unanswered_during_the_pause_takes_its_prompt_back() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    let mut prompt = message("m2", "user", "two");
    prompt["turnId"] = json!("t1");
    // The prompt was on screen: the user watched the turn, then pressed Esc.
    cli.app
        .view
        .transcript
        .add(&json!({"entry": prompt.clone()}));
    cli.app.session.taking_back = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one"), prompt]);
    answer["state"]["turns"] = json!([{"id": "t1", "status": "interrupted"}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    let rewind = cli.request("session/rewind").await;
    assert!(rewind["params"].to_string().contains("m2"), "{rewind}");
}

#[tokio::test(flavor = "current_thread")]
async fn an_interrupted_turn_whose_completion_was_dropped_offers_retry() {
    for completed_live in [false, true] {
        let mut cli = Harness::new(Status::Generating {
            since: vibe_rs::clock::now(),
        });
        let mut prompt = message("m2", "user", "two");
        prompt["turnId"] = json!("t1");
        let mut partial = message("m3", "assistant", "partial");
        partial["turnId"] = json!("t1");
        for entry in [&prompt, &partial] {
            cli.app.view.transcript.add(&json!({"entry": entry}));
        }
        cli.app.set_active_turn(Some("t1".into()));
        // Esc stops tracking the turn; its prompt and answer stay on screen.
        vibe_rs::commands::submission::send_interrupt(&mut cli.app, &cli.client);
        cli.request("turn/interrupt").await;
        if completed_live {
            let params = json!({"sessionId": SESSION, "eventId": 3, "turn": {"id": "t1", "status": "interrupted"}});
            cli.notify("turn/completed", params).await;
            cli.pump().await;
            vibe_rs::commands::retry::cancel(&mut cli.app);
        }
        cli.notify("connection/resync", json!({})).await;
        cli.pump().await;
        let read = cli.request("session/read").await;
        let mut answer = state(4, vec![message("m1", "user", "one"), prompt, partial]);
        answer["state"]["turns"] = json!([{"id": "t1", "status": "interrupted"}]);
        cli.answer(&read, answer).await;
        cli.pump().await;
        assert_eq!(
            cli.app.session.can_retry, !completed_live,
            "a dropped completion settles the interrupted turn; one shown live is not settled again"
        );
    }
}

#[tokio::test(flavor = "current_thread")]
async fn a_turn_that_ran_and_failed_within_the_pause_offers_retry() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["turns"] =
        json!([{"id": "t5", "status": "failed", "error": {"code": "backend_error"}}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(cli.app.session.can_retry);
}

#[tokio::test(flavor = "current_thread")]
async fn a_turn_that_failed_within_the_pause_shows_its_failure_once() {
    let mut cli = Harness::new(Status::Ready);
    for _ in 0..2 {
        cli.notify("connection/resync", json!({})).await;
        cli.pump().await;
        let read = cli.request("session/read").await;
        let mut answer = state(4, vec![message("m1", "user", "one")]);
        answer["state"]["turns"] = json!([{"id": "t5", "status": "failed", "error": {"code": "backend_error", "message": "boom"}}]);
        cli.answer(&read, answer).await;
        cli.pump().await;
    }
    let rows = cli
        .texts()
        .iter()
        .filter(|text| text.contains("boom"))
        .count();
    assert_eq!(rows, 1, "a second read of the same turn adds no row");
    assert!(cli.app.session.can_retry);
}

#[tokio::test(flavor = "current_thread")]
async fn a_session_switch_lets_a_resync_offer_retry_for_the_same_turn_again() {
    let mut cli = Harness::new(Status::Ready);
    for switch in [false, true] {
        if switch {
            cli.app.set_session_id("other".into());
            cli.app.set_session_id(SESSION.into());
            assert!(!cli.app.session.can_retry, "the switch drops the offer");
        }
        cli.notify("connection/resync", json!({})).await;
        cli.pump().await;
        let read = cli.request("session/read").await;
        let mut answer = state(4, vec![message("m1", "user", "one")]);
        answer["state"]["turns"] =
            json!([{"id": "t5", "status": "failed", "error": {"code": "backend_error"}}]);
        cli.answer(&read, answer).await;
        cli.pump().await;
        assert!(cli.app.session.can_retry);
    }
}

#[tokio::test(flavor = "current_thread")]
async fn a_turn_that_ran_within_the_pause_drops_an_earlier_retry_offer() {
    let mut cli = Harness::new(Status::Ready);
    vibe_rs::commands::retry::offer(&mut cli.app, None, None);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["turns"] = json!([{"id": "t5", "status": "completed"}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(!cli.app.session.can_retry);
}

#[tokio::test(flavor = "current_thread")]
async fn a_retry_offer_for_a_turn_already_shown_stays() {
    let mut cli = Harness::new(Status::Ready);
    let mut entry = message("m2", "assistant", "partial");
    entry["turnId"] = json!("t1");
    cli.app.view.transcript.add(&json!({"entry": entry}));
    vibe_rs::commands::retry::offer(&mut cli.app, Some("t1"), Some("failure-row".into()));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one"), entry]);
    answer["state"]["turns"] = json!([{"id": "t1", "status": "interrupted"}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(cli.app.session.can_retry);
    let presentation = cli.app.session.retry_presentation.as_ref().unwrap();
    assert!(
        presentation
            .transient_ids
            .contains(&"failure-row".to_owned()),
        "the rows the offer replaces are kept"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_turn_started_during_the_pause_drops_the_retry_offer() {
    let mut cli = Harness::new(Status::Ready);
    vibe_rs::commands::retry::offer(&mut cli.app, None, None);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["session"]["status"] = json!({"activeTurnId": "t2"});
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(!cli.app.session.can_retry);
}

#[tokio::test(flavor = "current_thread")]
async fn a_read_page_without_the_todo_effect_keeps_the_todo_list() {
    let mut cli = Harness::new(Status::Ready);
    let todo = vibe_rs::todo_tracker::TodoItem {
        id: "1".into(),
        content: "ship".into(),
        status: vibe_rs::todo_tracker::TodoStatus::Pending,
    };
    cli.app.todo_tracker.record(vec![todo]);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["historyBeforeCursor"] = json!("m0");
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert_eq!(cli.app.todo_tracker.todos().len(), 1);
}

#[tokio::test(flavor = "current_thread")]
async fn a_config_warning_from_the_runtime_read_is_shown() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.catch_up().await;
    let runtime = cli.request("runtime/read").await;
    let answer =
        json!({"runtime": {"config": {"validationWarnings": ["Model 'toto' is not available."]}}});
    cli.answer(&runtime, answer).await;
    cli.pump().await;
    assert!(cli
        .app
        .shown_config_warnings
        .contains("Model 'toto' is not available."));
}

#[tokio::test(flavor = "current_thread")]
async fn a_session_switch_after_catching_up_ends_the_cut_off() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    cli.answer(&read, state(8, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    cli.app.session.session_id = Some("other".into());
    let retrying = Notification {
        method: "turn/retrying".into(),
        params: json!({"sessionId": "other"}),
    };
    assert!(!vibe_rs::resync::intercept(
        &mut cli.app,
        &cli.client,
        &retrying
    ));
}

#[tokio::test(flavor = "current_thread")]
async fn a_folder_change_during_the_pause_is_followed() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.session.cwd = Some("/work/before".into());
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["session"]["cwd"] = json!("/work/after");
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert_eq!(cli.app.session.cwd.as_deref(), Some("/work/after"));
}

#[tokio::test(flavor = "current_thread")]
async fn the_runtime_is_read_again_for_the_context_meter() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.session.tokens = (10, 1000);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.catch_up().await;
    let runtime = cli.request("runtime/read").await;
    assert_eq!(runtime["params"]["sessionId"], SESSION);
    let answer = json!({"runtime": {"stats": {"contextTokens": 640}, "contextWindow": 1000}});
    cli.answer(&runtime, answer).await;
    cli.pump().await;
    assert_eq!(cli.app.session.tokens, (640, 1000));
}

#[tokio::test(flavor = "current_thread")]
async fn a_context_reset_during_the_pause_shows_unmeasured() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.session.tokens = (640, 1000);
    cli.app.session.context_reading = 640;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.catch_up().await;
    let runtime = cli.request("runtime/read").await;
    let answer = json!({"runtime": {"stats": {"contextTokens": 0}, "contextWindow": 1000}});
    cli.answer(&runtime, answer).await;
    cli.pump().await;
    assert_eq!(cli.app.session.tokens, (0, 1000));
    assert!(cli.app.session.context_unmeasured);
    assert_eq!(cli.app.session.context_reading, 0);
}

#[tokio::test(flavor = "current_thread")]
async fn a_runtime_read_measures_the_context_again() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.session.context_unmeasured = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.catch_up().await;
    let runtime = cli.request("runtime/read").await;
    let answer = json!({"runtime": {"stats": {"contextTokens": 300}, "contextWindow": 1000}});
    cli.answer(&runtime, answer).await;
    cli.pump().await;
    assert!(!cli.app.session.context_unmeasured);
    assert_eq!(cli.app.session.context_reading, 300);
}

#[tokio::test(flavor = "current_thread")]
async fn a_failed_runtime_read_is_sent_once_more() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.session.tokens = (10, 1000);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.catch_up().await;
    let first = cli.request("runtime/read").await;
    cli.fail(&first).await;
    cli.pump().await;
    let second = cli.request("runtime/read").await;
    let answer = json!({"runtime": {"stats": {"contextTokens": 640}, "contextWindow": 1000}});
    cli.answer(&second, answer).await;
    cli.pump().await;
    assert_eq!(cli.app.session.tokens, (640, 1000));
}

#[tokio::test(flavor = "current_thread")]
async fn a_runtime_read_that_fails_twice_is_given_up() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.catch_up().await;
    let first = cli.request("runtime/read").await;
    cli.fail(&first).await;
    cli.pump().await;
    let second = cli.request("runtime/read").await;
    cli.fail(&second).await;
    cli.pump().await;
    cli.settle_requests().await;
    let reads = cli
        .seen
        .iter()
        .filter(|method| *method == "runtime/read")
        .count();
    assert_eq!(reads, 2);
}

#[tokio::test(flavor = "current_thread")]
async fn only_the_latest_runtime_read_applies_after_two_resyncs() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.catch_up().await;
    let first = cli.request("runtime/read").await;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.catch_up().await;
    let second = cli.request("runtime/read").await;
    let newer = json!({"runtime": {"stats": {"contextTokens": 640}, "contextWindow": 1000}});
    cli.answer(&second, newer).await;
    cli.pump().await;
    let older = json!({"runtime": {"stats": {"contextTokens": 320}, "contextWindow": 1000}});
    cli.answer(&first, older).await;
    cli.pump().await;
    assert_eq!(cli.app.session.tokens, (640, 1000));
}

#[tokio::test(flavor = "current_thread")]
async fn a_runtime_update_during_the_runtime_read_wins_over_its_answer() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.session.tokens = (10, 1000);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    cli.catch_up().await;
    let read = cli.request("runtime/read").await;
    let update = json!({"sessionId": SESSION, "config": {"enable_sticky_prompt": true}});
    cli.notify("runtime/updated", update).await;
    cli.pump().await;
    let stale = json!({"runtime": {"stats": {"contextTokens": 320}, "contextWindow": 1000}});
    cli.answer(&read, stale).await;
    cli.pump().await;
    assert_eq!(cli.app.session.tokens, (10, 1000), "the stale read is left");
}

#[tokio::test(flavor = "current_thread")]
async fn a_stats_update_after_the_runtime_read_was_sent_keeps_the_meter() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    cli.answer(&read, state(3, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let runtime = cli.request("runtime/read").await;
    let stats = json!({"sessionId": SESSION, "eventId": 4, "stats": {"contextTokens": 700}, "contextWindow": 1000});
    cli.notify("session/statsUpdated", stats).await;
    cli.pump().await;
    let older = json!({"runtime": {"stats": {"contextTokens": 320}, "contextWindow": 1000}});
    cli.answer(&runtime, older).await;
    cli.pump().await;
    assert_eq!(cli.app.session.tokens, (700, 1000));
    assert_eq!(cli.app.session.stats.context_tokens, 700);
}

#[tokio::test(flavor = "current_thread")]
async fn a_stream_cut_off_during_the_pause_continues_silently() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    cli.app.set_active_turn(Some("t1".into()));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["turns"] = json!([{"id": "t1", "status": "failed", "error": {"code": "incomplete_stream", "message": "cut"}}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    let start = cli.request("turn/start").await;
    assert_eq!(start["params"]["sessionId"], SESSION);
    assert_eq!(cli.app.session.incomplete_stream_retries, 1);
}

#[tokio::test(flavor = "current_thread")]
async fn the_runtime_is_read_only_after_the_session_read_lands() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    // A stats update the read will cover is held, then dropped: the runtime read carries it.
    let stats = json!({"sessionId": SESSION, "eventId": 3, "stats": {"contextTokens": 700}, "contextWindow": 1000});
    cli.notify("session/statsUpdated", stats).await;
    cli.settle_requests().await;
    assert!(!cli.seen.iter().any(|method| method == "runtime/read"));
    cli.answer(&read, state(5, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let runtime = cli.request("runtime/read").await;
    let current = json!({"runtime": {"stats": {"contextTokens": 700}, "contextWindow": 1000}});
    cli.answer(&runtime, current).await;
    cli.pump().await;
    assert_eq!(cli.app.session.tokens, (700, 1000));
}

#[tokio::test(flavor = "current_thread")]
async fn a_turn_that_failed_during_the_pause_drops_the_queued_compact() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    cli.app.set_active_turn(Some("t1".into()));
    assert!(compact_queue::queue(&mut cli.app, "/compact"));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["turns"] = json!([{"id": "t1", "status": "failed", "error": {"code": "backend_error", "message": "boom"}}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(!compact_queue::is_queued(&cli.app));
    assert!(notice_text(&cli.app).is_some_and(|text| text.contains("the turn failed")));
}

#[tokio::test(flavor = "current_thread")]
async fn a_compact_kept_through_enter_runs_once_the_read_settles_the_interrupted_turn() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    cli.app.set_active_turn(Some("t1".into()));
    cli.app
        .view
        .transcript
        .add(&json!({"entry": message("m1", "user", "one")}));
    assert!(compact_queue::queue(&mut cli.app, "/compact"));
    assert!(compact_queue::run_now(&mut cli.app, &cli.client));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["turns"] = json!([{"id": "t1", "status": "interrupted"}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(!compact_queue::kept_through_interrupt(&cli.app));
    let (config_tx, _config_rx) = tokio::sync::mpsc::channel(1);
    assert!(vibe_rs::commands::waiting::flush(
        &mut cli.app,
        &cli.client,
        &config_tx
    ));
    cli.request("session/compact").await;
    assert_eq!(notice_text(&cli.app), None);
}

#[tokio::test(flavor = "current_thread")]
async fn a_turn_refused_for_its_key_during_the_pause_asks_for_the_key() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    let runtime = json!({"runtime": {"config": {
        "activeModel": {"alias": "opus", "thinking": "off"},
        "models": [{"alias": "opus", "displayName": "Opus", "thinking": "off",
                    "missingApiKey": {"provider": "anthropic", "envVar": "ANTHROPIC_API_KEY"}}]
    }}});
    vibe_rs::event_handler::apply_runtime_value(&mut cli.app, &runtime);
    cli.app.set_active_turn(Some("t1".into()));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["turns"] = json!([{"id": "t1", "status": "failed", "error": {"code": "invalid_api_key", "message": "Invalid API key"}}]);
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert!(cli.app.provider_key.open);
}

#[tokio::test(flavor = "current_thread")]
async fn a_read_older_than_events_let_go_settles_nothing() {
    let mut cli = Harness::new(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    cli.app.set_active_turn(Some("t1".into()));
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    let events = vibe_rs::resync::MAX_HELD as u64 + 1;
    burst(&mut cli, 1, events, "tick").await;
    // Older than the events let go: its failed turn is not settled from it.
    let mut stale = state(3, vec![message("m1", "user", "one")]);
    stale["state"]["turns"] = json!([{"id": "t1", "status": "failed", "error": {"code": "backend_error", "message": "boom"}}]);
    cli.answer(&first, stale).await;
    cli.pump().await;
    assert!(!cli.app.session.can_retry);
    assert!(matches!(cli.app.session.status, Status::Generating { .. }));
    let second = cli.request("session/read").await;
    let mut fresh = state(events, vec![message("m1", "user", "one")]);
    fresh["state"]["turns"] = json!([{"id": "t1", "status": "failed", "error": {"code": "backend_error", "message": "boom"}}]);
    cli.answer(&second, fresh).await;
    cli.pump().await;
    assert!(cli.app.session.can_retry);
    assert!(matches!(cli.app.session.status, Status::Ready));
}

#[tokio::test(flavor = "current_thread")]
async fn a_move_to_a_worktree_during_the_pause_is_followed() {
    let mut cli = Harness::new(Status::Ready);
    cli.app.session.cwd = Some("/work/checkout".into());
    cli.app.session.agent_config.cwd = Some("/work/checkout".into());
    cli.app.session.agent_config.trust_workspace = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut answer = state(4, vec![message("m1", "user", "one")]);
    answer["state"]["session"]["cwd"] = json!("/work/trees/fix/sub");
    answer["state"]["session"]["worktree"] =
        json!({"name": "fix", "branch": "fix", "path": "/work/trees/fix", "created": true});
    cli.answer(&read, answer).await;
    cli.pump().await;
    assert_eq!(cli.app.session.cwd.as_deref(), Some("/work/trees/fix/sub"));
    assert_eq!(
        cli.app.session.previous_cwd.as_deref(),
        Some("/work/checkout")
    );
    assert!(!cli.app.session.agent_config.trust_workspace);
    assert_eq!(
        cli.app.session.worktree.as_ref().map(|w| w.path.as_str()),
        Some("/work/trees/fix")
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_set_aside_read_adopted_after_failed_reads_drops_what_it_covers() {
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    let events = vibe_rs::resync::MAX_HELD as u64 + 1;
    burst(&mut cli, 1, events, "tick").await;
    // Kept behind the read after the cap let the others go; the read answered after it.
    cli.added(events + 1, "m2", "after the cap").await;
    cli.pump().await;
    let history = vec![
        message("m1", "user", "one"),
        message("m2", "assistant", "after the cap"),
    ];
    cli.answer(&first, state(events + 1, history)).await;
    cli.pump().await;
    let second = cli.request("session/read").await;
    cli.fail(&second).await;
    cli.pump().await;
    let third = cli.request("session/read").await;
    cli.fail(&third).await;
    cli.pump().await;
    assert_eq!(cli.texts(), ["one", "after the cap"]);
    assert!(matches!(
        cli.app.session.resync,
        vibe_rs::resync::Gate::Caught { event_id, .. } if event_id == events + 1
    ));
}

#[tokio::test(flavor = "current_thread")]
async fn paging_tries_again_once_a_set_aside_read_is_adopted_after_failed_reads() {
    let mut cli = Harness::new(Status::Ready);
    let paged: vibe_rs::server::PublicSessionState = serde_json::from_value(
        json!({"eventId": 1, "session": {"id": SESSION}, "history": [message("m1", "user", "one")],
            "historyBeforeCursor": "c0"}),
    )
    .unwrap();
    cli.app.view.transcript.load_snapshot(&paged);
    cli.app.view.at_top = true;
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let first = cli.request("session/read").await;
    // The page asked for while the read is in flight is refused.
    vibe_rs::older_history::load_older_history_page(&mut cli.app, &cli.client);
    let page = cli.request("session/history/list").await;
    let refusal = json!({"code": "stale_cursor", "message": "stale",
        "data": {"reason": "cursor_stale", "anchorCursor": null}});
    cli.send(json!({"jsonrpc": "2.0", "id": page["id"], "error": refusal}))
        .await;
    cli.pump().await;
    assert!(!vibe_rs::older_history::pending(&cli.app));
    // The read is lossy, fails twice, and its set-aside answer, with the refused cursor, is adopted.
    let events = vibe_rs::resync::MAX_HELD as u64 + 1;
    burst(&mut cli, 1, events, "tick").await;
    let mut answer = state(events, vec![message("m1", "user", "one")]);
    answer["state"]["historyBeforeCursor"] = json!("c0");
    cli.answer(&first, answer).await;
    cli.pump().await;
    let second = cli.request("session/read").await;
    cli.fail(&second).await;
    cli.pump().await;
    let third = cli.request("session/read").await;
    cli.fail(&third).await;
    cli.pump().await;

    assert!(matches!(
        cli.app.session.resync,
        vibe_rs::resync::Gate::Caught { .. }
    ));
    assert!(vibe_rs::older_history::pending(&cli.app));
}

// The guard is held across awaits on purpose: the runtime's config writes the startup cache under
// `VIBE_HOME`, which must stay the isolated home until the test ends; this current-thread test
// has no other task that could take the lock.
#[allow(clippy::await_holding_lock)]
#[tokio::test(flavor = "current_thread")]
async fn a_stale_runtime_read_keeps_the_newer_context_window() {
    let _home = super::setup_probe::locked_and_keyring_disabled();
    let mut cli = Harness::new(Status::Ready);
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    cli.answer(&read, state(3, vec![message("m1", "user", "one")]))
        .await;
    cli.pump().await;
    let runtime = cli.request("runtime/read").await;
    let stats = json!({"sessionId": SESSION, "eventId": 4, "stats": {"contextTokens": 700}, "contextWindow": 1000});
    cli.notify("session/statsUpdated", stats).await;
    cli.pump().await;
    // Older, with a config whose context window predates the meter's. Its theme is the active
    // one: applying a config sets the process-wide theme other tests render with.
    let theme = vibe_rs::ui::theme::active().name;
    let older = json!({"runtime": {
        "stats": {"contextTokens": 320},
        "contextWindow": 500,
        "config": {"theme": theme, "activeModel": {"alias": "m", "displayName": "M", "thinking": "off"}}
    }});
    cli.answer(&runtime, older).await;
    cli.pump().await;
    assert_eq!(cli.app.session.tokens, (700, 1000));
    assert_eq!(cli.app.subagents.main_tokens, (700, 1000));
}

#[tokio::test(flavor = "current_thread")]
async fn a_retry_whose_turn_ran_during_the_pause_is_no_longer_in_flight() {
    use vibe_rs::operation::{self, Kind};
    let mut cli = Harness::new(Status::Ready);
    let retry = operation::begin(&mut cli.app, Kind::Retry).expect("no operation runs");
    operation::await_turn(&mut cli.app, &retry, Some("t-retry".into()));
    assert!(cli.app.operation.is_some());
    cli.notify("connection/resync", json!({})).await;
    cli.pump().await;
    let read = cli.request("session/read").await;
    let mut entry = message("m1", "user", "retry");
    entry["turnId"] = json!("t-retry");
    cli.answer(&read, state(3, vec![entry])).await;
    cli.pump().await;
    assert!(cli.app.operation.is_none());
}
