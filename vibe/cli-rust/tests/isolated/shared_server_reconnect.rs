//! Reconnecting CLIs against fake shared servers: a kill elects one new server for all, a stop and a truncated closing, a frozen server, an attempt cut short, a reconnect ended with the CLI.

use std::time::{Duration, SystemTime};

use futures::future::join_all;
use serde_json::Value;
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::event_loop::reconnect::watch::{check, Checked};
use vibe_rs::server::{AgentConfig, WorktreeInput};
use vibe_rs::shared_server::heartbeat::STUCK_AFTER;
use vibe_rs::shared_server::reconnect::{dial, drive, wants, Landed, Progress, RealPacer, Target};

use super::shared_server::{fake_launch, Home, BUILD};
use super::shared_server_fake::{alive, requests, started};

fn target() -> Target {
    Target {
        build: BUILD.into(),
        endpoint: None,
    }
}

/// A worktree session's config: the warm-up start on reconnect must not create another.
fn config() -> AgentConfig {
    AgentConfig {
        cwd: Some("/work".into()),
        worktree: Some(WorktreeInput::Auto { prompt: None }),
        ..AgentConfig::default()
    }
}

async fn attach(id: &str) -> Landed {
    dial(&fake_launch(), &target(), "/work", id, &config())
        .await
        .expect("attached")
}

/// What one CLI's reconnect does after its server is lost.
async fn reconnect(id: String) -> Landed {
    let (tx, mut rx) = mpsc::channel(64);
    let deadline = vibe_rs::clock::real_now() + Duration::from_secs(60);
    let launch = fake_launch();
    drive(deadline, tx, RealPacer, |_| {
        let (launch, id) = (launch.clone(), id.clone());
        async move { dial(&launch, &target(), "/work", &id, &config()).await }
    })
    .await;
    let mut last = None;
    while let Ok(progress) = rx.try_recv() {
        last = Some(progress);
    }
    match last {
        Some(Progress::Landed { landed, .. }) => *landed,
        other => panic!("no reconnect: {other:?}"),
    }
}

/// Wait for the end of `landed`'s stream; the closing reason the server sent first, if any.
async fn lost(mut landed: Landed) -> Option<String> {
    landed.crash_rx.changed().await.unwrap();
    assert!(*landed.crash_rx.borrow(), "the CLI did not close it");
    landed.client.closing_reason()
}

fn pid(landed: &Landed) -> u32 {
    landed.client.server_pid().unwrap()
}

#[tokio::test(flavor = "current_thread")]
async fn clis_that_lose_their_server_to_a_kill_elect_one_new_server_and_all_resume() {
    let home = Home::new("serve");
    let ids: Vec<String> = (1..=4).map(|n| format!("session-{n}")).collect();
    let first = join_all(ids.iter().map(|id| attach(id))).await;
    let old = pid(&first[0]);
    assert!(first.iter().all(|landed| pid(landed) == old));
    // SAFETY: the fake this test started.
    unsafe { libc::kill(old as i32, libc::SIGKILL) };
    for landed in first {
        let closing = lost(landed).await;
        assert!(
            wants(true, true, closing.as_deref(), true),
            "a kill reconnects"
        );
    }
    let again = join_all(ids.iter().cloned().map(reconnect)).await;
    let new = pid(&again[0]);
    assert_ne!(new, old);
    assert!(
        again.iter().all(|landed| pid(landed) == new),
        "one server for all"
    );
    let servers = started(&home.path());
    assert_eq!(servers.len(), 2, "exactly one new server: {servers:?}");
    assert_eq!(servers.iter().filter(|pid| alive(**pid)).count(), 1);
    let mut resumed: Vec<String> = requests(&home.path(), new, "session/resume")
        .iter()
        .map(|params| params["sessionId"].as_str().unwrap().to_owned())
        .collect();
    resumed.sort();
    assert_eq!(resumed, ids);
    let starts = requests(&home.path(), new, "session/start");
    assert_eq!(
        starts.len(),
        ids.len(),
        "a warm-up start before each resume"
    );
    for start in &starts {
        assert_eq!(start["kind"], "ephemeral");
        assert_eq!(start["agentConfig"].get("worktree"), None::<&Value>);
    }
}

#[tokio::test(flavor = "current_thread")]
async fn a_server_that_says_it_is_closing_is_a_stop_and_no_reconnect() {
    let home = Home::new("close_after_resume");
    let landed = attach("session-1").await;
    let closing = lost(landed).await;
    assert_eq!(closing.as_deref(), Some("stop"));
    assert!(!wants(true, true, closing.as_deref(), true));
    assert_eq!(started(&home.path()).len(), 1);
}

#[tokio::test(flavor = "current_thread")]
async fn a_server_that_dies_mid_closing_frame_is_a_crash_and_reconnects() {
    let home = Home::new("truncate_after_resume");
    let landed = attach("session-1").await;
    let old = pid(&landed);
    let closing = lost(landed).await;
    assert_eq!(closing, None, "a cut frame is no closing");
    assert!(wants(true, true, None, true));
    let again = reconnect("session-1".into()).await;
    assert_ne!(pid(&again), old);
    assert_eq!(started(&home.path()).len(), 2);
}

#[tokio::test(flavor = "current_thread")]
async fn a_frozen_server_is_not_answering_then_stuck_but_never_killed() {
    let home = Home::new("freeze_after_resume");
    let landed = attach("session-1").await;
    let server = pid(&landed);
    let endpoint = landed.endpoint.clone();
    assert!(endpoint.is_some());
    let mut app = App::default();
    app.set_status(vibe_rs::app::Status::Ready);
    app.reconnect.target = Some(Target {
        build: BUILD.into(),
        endpoint,
    });
    let _reply = landed
        .client
        .send_now("session/compact", serde_json::json!({}))
        .unwrap();
    let (now, wall) = (vibe_rs::clock::real_now(), SystemTime::now());
    assert_eq!(
        check(&mut app, &landed.client, now, wall, STUCK_AFTER),
        Checked::Unchanged
    );
    let busy = Duration::from_secs(20);
    assert_eq!(
        check(
            &mut app,
            &landed.client,
            now + busy,
            wall + busy,
            STUCK_AFTER
        ),
        Checked::Redraw
    );
    let late = STUCK_AFTER + Duration::from_secs(5);
    assert_eq!(
        check(
            &mut app,
            &landed.client,
            now + late,
            wall + late,
            STUCK_AFTER
        ),
        Checked::Stuck
    );
    assert!(alive(server as i32), "the client never kills the server");
    assert_eq!(started(&home.path()).len(), 1);
}

fn lines_in(home: &Home, file: &str) -> String {
    std::fs::read_to_string(home.path().join(file)).unwrap_or_default()
}

async fn until(what: &str, mut done: impl FnMut() -> bool) {
    let began = vibe_rs::clock::real_now();
    while !done() {
        assert!(
            vibe_rs::clock::real_now().duration_since(began) < Duration::from_secs(10),
            "{what}"
        );
        vibe_rs::clock::sleep_real(Duration::from_millis(20)).await;
    }
}

#[tokio::test(flavor = "current_thread")]
async fn an_attempt_cut_short_while_its_resume_waits_hangs_up_so_the_server_lets_the_session_go() {
    let home = Home::new("hold_resume");
    let (launch, target, config) = (fake_launch(), target(), config());
    let mut attempt = Box::pin(dial(&launch, &target, "/work", "session-1", &config));
    tokio::select! {
        landed = &mut attempt => panic!("a held resume landed: {:?}", landed.map(|_| ())),
        () = until("the resume was never sent", || {
            lines_in(&home, "fake-requests").contains("session/resume")
        }) => {}
    }
    assert_eq!(lines_in(&home, "fake-closed"), "");
    drop(attempt);
    until("the cut attempt left its connection open", || {
        lines_in(&home, "fake-closed") == "closed\n"
    })
    .await;
}

#[tokio::test(flavor = "current_thread")]
async fn a_cli_shutting_down_mid_reconnect_hangs_up_its_half_attached_connection() {
    let home = Home::new("hold_resume");
    let mut app = App::default();
    app.set_session_id("session-1".to_owned());
    app.session.session_log_enabled = true;
    app.session.session_persisted = true;
    app.session.cwd = Some("/work".into());
    app.reconnect.target = Some(target());
    app.set_status(vibe_rs::app::Status::Ready);
    let (ours, theirs) = tokio::io::duplex(1 << 10);
    let (lost_client, mut notifications, mut crash) = vibe_rs::server::Client::over_stream(ours);
    drop(theirs);
    crash.changed().await.unwrap();
    let lost = vibe_rs::event_loop::reconnect::Lost {
        deferred: &mut None,
        notifications: &mut notifications,
    };
    let (running, _) = vibe_rs::event_loop::reconnect::on_close(
        &mut app,
        &lost_client,
        &fake_launch(),
        true,
        lost,
    );
    let running = running.expect("a saved shared session reconnects");
    until("the reconnect never sent its resume", || {
        lines_in(&home, "fake-requests").contains("session/resume")
    })
    .await;
    assert_eq!(lines_in(&home, "fake-closed"), "");
    drop(running);
    until(
        "the CLI ended with its reconnect's connection still open",
        || lines_in(&home, "fake-closed") == "closed\n",
    )
    .await;
}
