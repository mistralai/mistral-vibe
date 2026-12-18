//! Older history pages prepend above the transcript and track the paging cursor.

use serde_json::{json, Value};
use vibe_rs::older_history::{is_stale_cursor, parse_page};
use vibe_rs::server::PublicSessionState;
use vibe_rs::server::{RequestFailure, RpcError};
use vibe_rs::transcript::{HistoryCursor, Transcript};
use vibe_rs::utils::transcript_cache::{EntryGeometry, TranscriptCache};

fn message(index: usize) -> Value {
    json!({"id": format!("message-{index}"), "type": "message", "role": "assistant",
        "content": [{"type": "text", "text": format!("Message {index}")}]})
}

fn state(id: &str, history: Vec<Value>, before: Option<&str>) -> PublicSessionState {
    serde_json::from_value(
        json!({"eventId": 1, "session": {"id": id}, "history": history,
        "historyBeforeCursor": before}),
    )
    .unwrap()
}

fn cursor(before: &str) -> HistoryCursor {
    HistoryCursor {
        session_id: "saved".into(),
        before: before.into(),
    }
}

fn ids(transcript: &Transcript) -> Vec<String> {
    transcript
        .lines()
        .map(|entry| entry.id.to_owned())
        .collect()
}

fn loaded() -> Transcript {
    let mut transcript = Transcript::default();
    transcript.load_snapshot(&state(
        "saved",
        (4..6).map(message).collect(),
        Some("message-4"),
    ));
    transcript
}

#[test]
fn a_resumed_page_keeps_its_cursor() {
    assert_eq!(loaded().history_before_cursor(), Some(&cursor("message-4")));
    let mut complete = Transcript::default();
    complete.load_snapshot(&state("saved", vec![message(0)], None));
    assert_eq!(complete.history_before_cursor(), None);
}

#[test]
fn pages_prepend_in_order_until_the_first_entry() {
    let mut transcript = loaded();
    let added = transcript.prepend_history(
        &cursor("message-4"),
        (2..4).map(message).collect(),
        Some("message-2".into()),
    );
    assert_eq!(added, Some(2));
    assert_eq!(
        transcript.history_before_cursor(),
        Some(&cursor("message-2"))
    );
    let added =
        transcript.prepend_history(&cursor("message-2"), (0..2).map(message).collect(), None);
    assert_eq!(added, Some(2));
    assert_eq!(transcript.history_before_cursor(), None);
    let expected: Vec<String> = (0..6).map(|index| format!("message-{index}")).collect();
    assert_eq!(ids(&transcript), expected);
    assert_eq!(transcript.entry(5).unwrap().id, "message-5");
}

#[test]
fn a_stale_answer_is_ignored() {
    let mut transcript = loaded();
    let added = transcript.prepend_history(&cursor("message-9"), vec![message(0)], None);
    assert_eq!(added, None);
    assert_eq!(transcript.entry_count(), 2);
    assert_eq!(
        transcript.history_before_cursor(),
        Some(&cursor("message-4"))
    );
}

#[test]
fn a_page_that_names_its_own_cursor_ends_paging() {
    let mut transcript = loaded();
    let added = transcript.prepend_history(
        &cursor("message-4"),
        vec![message(4)],
        Some("message-4".into()),
    );
    assert_eq!(added, Some(0));
    assert_eq!(transcript.history_before_cursor(), None);
    assert_eq!(transcript.entry_count(), 2);
}

#[test]
fn a_page_of_entries_already_shown_moves_the_cursor_back() {
    let mut transcript = loaded();
    let added = transcript.prepend_history(
        &cursor("message-4"),
        vec![message(4)],
        Some("message-2".into()),
    );
    assert_eq!(added, Some(0));
    assert_eq!(
        transcript.history_before_cursor(),
        Some(&cursor("message-2"))
    );
    assert_eq!(transcript.entry_count(), 2);
}

#[test]
fn a_live_snapshot_keeps_the_paged_prefix_and_its_cursor() {
    let mut transcript = loaded();
    transcript.prepend_history(
        &cursor("message-4"),
        (2..4).map(message).collect(),
        Some("message-2".into()),
    );
    transcript.load_live_snapshot(&state(
        "saved",
        (5..7).map(message).collect(),
        Some("message-5"),
    ));
    assert_eq!(transcript.entry_count(), 5);
    assert_eq!(
        transcript.history_before_cursor(),
        Some(&cursor("message-2"))
    );
    transcript.load_live_snapshot(&state(
        "saved",
        (8..10).map(message).collect(),
        Some("message-8"),
    ));
    assert_eq!(transcript.entry_count(), 2);
    assert_eq!(
        transcript.history_before_cursor(),
        Some(&cursor("message-8"))
    );
}

#[test]
fn the_cursor_follows_snapshots_and_clears() {
    let mut transcript = loaded();
    let saved = transcript.snapshot();
    transcript.load_snapshot(&state("other", vec![message(0)], None));
    transcript.restore(saved);
    assert_eq!(
        transcript.history_before_cursor(),
        Some(&cursor("message-4"))
    );
    transcript.clear();
    assert_eq!(transcript.history_before_cursor(), None);
}

#[test]
fn shifted_entries_keep_their_cached_heights() {
    let mut transcript = loaded();
    let rev = transcript.entry(1).unwrap().rev;
    let mut cache = TranscriptCache::default();
    cache.ensure_context(80, 0, false, false);
    let geometry = EntryGeometry {
        height: 7,
        prewrapped: false,
    };
    cache.geometry(1, rev, || geometry);
    transcript.prepend_history(&cursor("message-4"), (2..4).map(message).collect(), None);
    cache.start_older_history(2);
    assert_eq!(transcript.entry(3).unwrap().rev, rev);
    let cached = cache.geometry(3, rev, || unreachable!("height was cached"));
    assert_eq!(cached.height, 7);
    assert_eq!(cache.history_from(), 2);
    assert!(cache.advance_history(&transcript));
    assert_eq!(cache.history_from(), 0);
}

fn tool(id: &str) -> Value {
    json!({"id": id, "type": "effect", "detail": {"kind": "shell"}, "state": {"status": "completed"}})
}

#[test]
fn a_tool_group_across_the_seam_measures_again() {
    let mut transcript = Transcript::default();
    transcript.load_snapshot(&state(
        "saved",
        vec![tool("tool-2"), message(3), message(4)],
        Some("tool-2"),
    ));
    let revs: Vec<u64> = (0..3)
        .map(|index| transcript.entry(index).unwrap().rev)
        .collect();
    transcript.prepend_history(&cursor("tool-2"), vec![message(0), tool("tool-1")], None);
    assert_ne!(transcript.entry(2).unwrap().rev, revs[0]);
    assert!(!transcript.entry(2).unwrap().group.unwrap().first);
    assert!(transcript.entry(1).unwrap().group.unwrap().first);
    assert_ne!(transcript.entry(3).unwrap().rev, revs[1]);
    assert_eq!(transcript.entry(4).unwrap().rev, revs[2]);
}

#[test]
fn a_reply_without_items_is_a_failure() {
    assert!(parse_page(&json!({"nextCursor": "message-2"})).is_none());
    assert!(parse_page(&json!({})).is_none());
}

#[test]
fn a_reply_with_items_parses_its_cursor() {
    let page = parse_page(&json!({"items": [message(0)], "nextCursor": "message-0"})).unwrap();
    assert_eq!(page.items, vec![message(0)]);
    assert_eq!(page.next_cursor.as_deref(), Some("message-0"));
    let page = parse_page(&json!({"items": [], "nextCursor": null})).unwrap();
    assert!(page.items.is_empty());
    assert_eq!(page.next_cursor, None);
}

#[test]
fn only_a_stale_cursor_refusal_reads_the_history_again() {
    let refusal = |code: &str| {
        anyhow::Error::new(RequestFailure::Rpc(RpcError {
            code: json!(code),
            message: String::new(),
            data: None,
        }))
    };
    assert!(is_stale_cursor(&refusal("stale_cursor")));
    assert!(!is_stale_cursor(&refusal("conflict")));
    assert!(!is_stale_cursor(&anyhow::anyhow!("stale_cursor")));
}

mod stale_cursor_over_a_stream {
    use std::sync::Arc;
    use std::time::Duration;

    use serde_json::{json, Value};
    use tokio::io::{
        AsyncBufReadExt, AsyncWriteExt, BufReader, DuplexStream, Lines, ReadHalf, WriteHalf,
    };
    use tokio::sync::mpsc;
    use vibe_rs::app::{App, Status};
    use vibe_rs::commands::CommandEvent;
    use vibe_rs::server::{Client, Notification, PublicSessionState};
    use vibe_rs::ui_event::UiEvent;

    use crate::feedback_support::{notice_text, warnings};
    use crate::support::{message, redraw};

    struct Harness {
        app: App,
        client: Arc<Client>,
        events: mpsc::Receiver<UiEvent>,
        _commands: mpsc::Receiver<CommandEvent>,
        _notifications: mpsc::Receiver<Notification>,
        requests: Lines<BufReader<ReadHalf<DuplexStream>>>,
        server: WriteHalf<DuplexStream>,
    }

    fn state(cursor: &str, id: &str) -> Value {
        json!({"eventId": 1, "session": {"id": "s"}, "historyBeforeCursor": cursor,
            "history": [{"id": id, "type": "message", "role": "assistant",
                "content": [{"type": "text", "text": id}]}]})
    }

    impl Harness {
        fn new() -> Self {
            let (ours, theirs) = tokio::io::duplex(1 << 20);
            let (client, notifications, _crash) = Client::over_stream(ours);
            let (read, server) = tokio::io::split(theirs);
            let (events_tx, events) = mpsc::channel(16);
            let (commands_tx, commands) = mpsc::channel(16);
            let mut app = App::default();
            app.session.session_id = Some("s".into());
            app.session.status = Status::Ready;
            app.events = Some(events_tx);
            app.command_tx = Some(commands_tx);
            let loaded: PublicSessionState =
                serde_json::from_value(state("c0", "message-5")).unwrap();
            app.view.transcript.load_snapshot(&loaded);
            app.view.at_top = true;
            Self {
                app,
                client: Arc::new(client),
                events,
                _commands: commands,
                _notifications: notifications,
                requests: BufReader::new(read).lines(),
                server,
            }
        }

        /// The next request of `method`; others are answered with `null`.
        async fn request(&mut self, method: &str) -> Value {
            loop {
                let line = tokio::time::timeout(Duration::from_secs(5), self.requests.next_line())
                    .await
                    .unwrap_or_else(|_| panic!("no {method} request"))
                    .unwrap()
                    .expect("the client is connected");
                let request: Value = serde_json::from_str(&line).unwrap();
                if request["method"] == method {
                    return request;
                }
                if let Some(id) = request.get("id") {
                    self.send(json!({"jsonrpc": "2.0", "id": id, "result": null}))
                        .await;
                }
            }
        }

        /// Whether a `method` request comes within a moment; other requests are answered `null`.
        async fn requested_within_a_moment(&mut self, method: &str) -> bool {
            while let Ok(line) =
                tokio::time::timeout(Duration::from_millis(300), self.requests.next_line()).await
            {
                let request: Value = serde_json::from_str(&line.unwrap().unwrap()).unwrap();
                if request["method"] == method {
                    return true;
                }
                if let Some(id) = request.get("id") {
                    self.send(json!({"jsonrpc": "2.0", "id": id, "result": null}))
                        .await;
                }
            }
            false
        }

        async fn send(&mut self, frame: Value) {
            self.server
                .write_all(format!("{frame}\n").as_bytes())
                .await
                .unwrap();
        }

        async fn pump(&mut self) {
            for _ in 0..10 {
                tokio::time::sleep(Duration::from_millis(20)).await;
                while let Ok(event) = self.events.try_recv() {
                    vibe_rs::ui_event::apply(&mut self.app, &self.client, event);
                }
            }
        }

        async fn fail(&mut self, request: &Value) {
            let error = json!({"code": -32603, "message": "read failed"});
            self.send(json!({"jsonrpc": "2.0", "id": request["id"], "error": error}))
                .await;
        }

        async fn refuse(&mut self, request: &Value) {
            let error = json!({"code": "stale_cursor", "message": "stale",
                "data": {"reason": "cursor_stale", "anchorCursor": null}});
            self.send(json!({"jsonrpc": "2.0", "id": request["id"], "error": error}))
                .await;
        }

        async fn start_rewind_page(&mut self) -> Value {
            vibe_rs::rewind::command(&mut self.app, &self.client);
            assert!(self.app.rewind.older);
            vibe_rs::older_history::load_older_history_page(&mut self.app, &self.client);
            self.request("session/history/list").await
        }
    }

    #[tokio::test(flavor = "current_thread")]
    async fn a_refused_cursor_reads_the_session_again_and_is_not_sent_while_it_is_read() {
        let mut harness = Harness::new();
        vibe_rs::older_history::load_older_history_page(&mut harness.app, &harness.client);
        let page = harness.request("session/history/list").await;
        harness.refuse(&page).await;
        harness.pump().await;
        let read = harness.request("session/read").await;

        // The next frame, with the read still in flight, must not ask again.
        assert!(!vibe_rs::older_history::pending(&harness.app));
        vibe_rs::older_history::load_older_history_page(&mut harness.app, &harness.client);
        assert!(
            !harness
                .requested_within_a_moment("session/history/list")
                .await,
            "the refused cursor was sent again"
        );

        harness
            .send(json!({"jsonrpc": "2.0", "id": read["id"], "result": {"state": state("c9", "message-5")}}))
            .await;
        harness.pump().await;
        assert_eq!(
            harness
                .app
                .view
                .transcript
                .history_before_cursor()
                .map(|c| c.before.as_str()),
            Some("c9")
        );
        assert!(vibe_rs::older_history::pending(&harness.app));
    }

    #[tokio::test(flavor = "current_thread")]
    async fn a_refusal_of_a_cursor_the_transcript_moved_past_changes_nothing() {
        let mut harness = Harness::new();
        vibe_rs::older_history::load_older_history_page(&mut harness.app, &harness.client);
        let page = harness.request("session/history/list").await;
        // The page the refused cursor asked for was answered by another path meanwhile.
        let cursor = vibe_rs::transcript::HistoryCursor {
            session_id: "s".into(),
            before: "c0".into(),
        };
        let older = json!({"id": "message-4", "type": "message", "role": "assistant",
            "content": [{"type": "text", "text": "message-4"}]});
        harness
            .app
            .view
            .transcript
            .prepend_history(&cursor, vec![older], Some("c1".into()));

        harness.refuse(&page).await;
        harness.pump().await;

        assert!(
            !harness.requested_within_a_moment("session/read").await,
            "a cursor already replaced started a session read"
        );
        assert!(vibe_rs::older_history::pending(&harness.app));
    }

    #[tokio::test(flavor = "current_thread")]
    async fn a_refusal_while_a_session_read_is_in_flight_does_not_restart_it() {
        let mut harness = Harness::new();
        vibe_rs::resync::on_resync(&mut harness.app, &harness.client);
        let read = harness.request("session/read").await;
        vibe_rs::older_history::load_older_history_page(&mut harness.app, &harness.client);
        let page = harness.request("session/history/list").await;

        harness.refuse(&page).await;
        harness.pump().await;

        assert!(vibe_rs::resync::reading(&harness.app));
        assert!(
            !harness.requested_within_a_moment("session/read").await,
            "the refusal restarted the read that holds the session events"
        );
        harness
            .send(json!({"jsonrpc": "2.0", "id": read["id"], "result": {"state": state("c9", "message-5")}}))
            .await;
        harness.pump().await;
        assert_eq!(
            harness
                .app
                .view
                .transcript
                .history_before_cursor()
                .map(|c| c.before.as_str()),
            Some("c9")
        );
    }

    #[tokio::test(flavor = "current_thread")]
    async fn a_resync_lets_paging_try_its_cursor_again_after_a_failed_recovery() {
        let mut harness = Harness::new();
        vibe_rs::older_history::load_older_history_page(&mut harness.app, &harness.client);
        let page = harness.request("session/history/list").await;
        harness.refuse(&page).await;
        harness.pump().await;
        assert!(!vibe_rs::older_history::pending(&harness.app));

        vibe_rs::resync::on_resync(&mut harness.app, &harness.client);

        assert!(vibe_rs::older_history::pending(&harness.app));
    }

    #[tokio::test(flavor = "current_thread")]
    async fn paging_tries_again_once_the_recovery_read_gave_up() {
        let mut harness = Harness::new();
        vibe_rs::resync::on_resync(&mut harness.app, &harness.client);
        let first = harness.request("session/read").await;
        vibe_rs::older_history::load_older_history_page(&mut harness.app, &harness.client);
        let page = harness.request("session/history/list").await;
        harness.refuse(&page).await;
        harness.pump().await;
        assert!(!vibe_rs::older_history::pending(&harness.app));

        harness.fail(&first).await;
        harness.pump().await;
        let retry = harness.request("session/read").await;
        harness.fail(&retry).await;
        harness.pump().await;

        assert!(!vibe_rs::resync::reading(&harness.app));
        assert!(vibe_rs::older_history::pending(&harness.app));
    }

    #[tokio::test(flavor = "current_thread")]
    async fn paging_asks_a_cursor_again_after_a_failed_recovery_only_once() {
        let mut harness = Harness::new();
        for round in 0..2 {
            vibe_rs::older_history::load_older_history_page(&mut harness.app, &harness.client);
            let page = harness.request("session/history/list").await;
            harness.refuse(&page).await;
            harness.pump().await;
            let first = harness.request("session/read").await;
            harness.fail(&first).await;
            harness.pump().await;
            let retry = harness.request("session/read").await;
            harness.fail(&retry).await;
            harness.pump().await;
            // The first give-up lets paging try again; the second one does not.
            assert_eq!(vibe_rs::older_history::pending(&harness.app), round == 0);
        }
        vibe_rs::older_history::load_older_history_page(&mut harness.app, &harness.client);
        assert!(
            !harness
                .requested_within_a_moment("session/history/list")
                .await,
            "the refused cursor was asked a third time"
        );
    }

    #[tokio::test(flavor = "current_thread")]
    async fn a_refused_or_failed_page_cancels_rewind_command_without_no_message_warning() {
        let mut refused = Harness::new();
        let page = refused.start_rewind_page().await;
        refused.refuse(&page).await;
        refused.pump().await;
        assert!(!refused.app.rewind.older);
        assert!(warnings(&refused.app).is_empty());

        // Calling /rewind again while that cursor is still refused warns instead of waiting.
        vibe_rs::rewind::command(&mut refused.app, &refused.client);
        assert!(!refused.app.rewind.older);
        assert_eq!(warnings(&refused.app), ["No message to rewind to."]);

        let mut failed = Harness::new();
        let page = failed.start_rewind_page().await;
        failed.fail(&page).await;
        failed.pump().await;
        assert!(!failed.app.rewind.older);
        assert_eq!(
            notice_text(&failed.app),
            Some("Failed to load older messages.")
        );
        assert!(warnings(&failed.app).is_empty());
    }

    #[tokio::test(flavor = "current_thread")]
    async fn rewind_command_pages_past_a_large_promptless_page() {
        let mut harness = Harness::new();
        let first = harness.start_rewind_page().await;
        assert_eq!(first["params"]["page"]["cursor"], "c0");

        let items: Vec<_> = (0..30)
            .map(|i| {
                message(
                    &format!("a{i}"),
                    "assistant",
                    &format!("work {i}\n\nmore {i}"),
                )
            })
            .collect();
        harness
            .send(json!({
                "jsonrpc": "2.0",
                "id": first["id"],
                "result": {"items": items, "nextCursor": "c1"},
            }))
            .await;
        harness.pump().await;
        assert!(harness.app.rewind.older);
        assert!(harness.app.view.transcript_cache.preparing_history());

        // Advance mounting and scroll easing frames as redraw_frame does.
        for _ in 0..30 {
            let mounting = harness
                .app
                .view
                .transcript_cache
                .advance_history(&harness.app.view.transcript);
            harness.app.view.scroll = vibe_rs::utils::scroll::ease_scroll(
                harness.app.view.scroll,
                harness.app.view.scroll_target,
            );
            redraw(&mut harness.app);
            vibe_rs::older_history::load_older_history_page(&mut harness.app, &harness.client);
            if !mounting && harness.app.view.scroll == harness.app.view.scroll_target {
                break;
            }
        }
        assert!(
            harness.app.view.at_top,
            "top pin must survive multi-frame mounting"
        );
        let second = harness.request("session/history/list").await;
        assert_eq!(second["params"]["page"]["cursor"], "c1");

        harness
            .send(json!({
                "jsonrpc": "2.0",
                "id": second["id"],
                "result": {"items": [message("u1", "user", "fix it")], "nextCursor": null},
            }))
            .await;
        harness.pump().await;
        let read = harness.request("session/rewind/read").await;
        assert_eq!(read["params"]["entryId"], "u1");
        assert!(!harness.app.rewind.older);
        assert_eq!(harness.app.view.top_pin, None);
        assert!(warnings(&harness.app).is_empty());
    }

    #[tokio::test(flavor = "current_thread")]
    async fn cursor_mismatch_and_session_switch_do_not_stall_or_leak_rewind() {
        let mut mismatch = Harness::new();
        let stale = mismatch.start_rewind_page().await;
        // A newer snapshot clears the cursor before the in-flight page returns.
        let replaced: PublicSessionState = serde_json::from_value(json!({
            "eventId": 2,
            "session": {"id": "s"},
            "history": [message("m1", "assistant", "updated")],
        }))
        .unwrap();
        mismatch.app.view.transcript.load_snapshot(&replaced);
        mismatch
            .send(json!({
                "jsonrpc": "2.0",
                "id": stale["id"],
                "result": {"items": [], "nextCursor": null},
            }))
            .await;
        mismatch.pump().await;
        assert!(!mismatch.app.rewind.older);
        assert_eq!(mismatch.app.view.top_pin, None);

        // Mid-switch landing (switch::start before adopt) must not warn or reopen rewind.
        let mut switching = Harness::new();
        let old_page = switching.start_rewind_page().await;
        switching.app.sessions_page.busy = Some("s2".into());
        vibe_rs::sessions_page::actions::after_trust_open(
            &mut switching.app,
            &switching.client,
            "s2".into(),
            0,
            vibe_rs::trust_gate::Outcome::Trusted,
        );
        assert!(vibe_rs::sessions_page::switching(&switching.app));
        assert!(!switching.app.rewind.older);
        assert_eq!(switching.app.view.top_pin, None);
        switching
            .send(json!({
                "jsonrpc": "2.0",
                "id": old_page["id"],
                "result": {"items": [], "nextCursor": null},
            }))
            .await;
        switching.pump().await;
        assert!(!switching.app.rewind.older);
        assert!(warnings(&switching.app).is_empty());

        // Adopting a different session ID clears any pending rewind wait via set_session_id.
        let mut adopted = Harness::new();
        let _ = adopted.start_rewind_page().await;
        adopted.app.set_session_id("s2".into());
        assert!(!adopted.app.rewind.older);
        assert_eq!(adopted.app.view.top_pin, None);
    }
}
