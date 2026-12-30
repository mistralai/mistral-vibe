//! The election past its deadline.

use std::collections::HashMap;
use std::time::Duration;

use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixListener;

use super::{
    descends_from, find_or_start, overloaded_retry_pause, Election, LAUNCHER_DEPTH,
    OVERLOADED_RETRY_PAUSE,
};
use crate::server::Launch;
use crate::shared_server::endpoint::SharedEndpoint;
use crate::shared_server::outcome::FallbackReason;
use crate::shared_server::run_dir::{self, Rendezvous};
use crate::shared_server::{rendezvous_for, spawn::SpawnParams};

const BUILD: &str = "3.2.0+r.0123456789ab";

/// A prepared run dir, and a launch whose start would fail with `SpawnFailed`.
struct Fixture {
    home: tempfile::TempDir,
    rendezvous: Rendezvous,
    address: SharedEndpoint,
    launch: Launch,
}

impl Fixture {
    fn new() -> Self {
        // Under `/tmp`: a long `TMPDIR` would make a socket path over the 104-byte limit.
        let home = tempfile::Builder::new()
            .prefix("vs")
            .tempdir_in("/tmp")
            .unwrap();
        // SAFETY: `geteuid` cannot fail.
        let uid = unsafe { libc::geteuid() };
        let rendezvous = rendezvous_for(BUILD, home.path(), &uid.to_string());
        run_dir::prepare(&rendezvous.run_dir, home.path(), uid).unwrap();
        let launch = Launch {
            program: home.path().join("no-such-server").display().to_string(),
            args: Vec::new(),
            cwd: None,
        };
        let address = rendezvous.address(home.path());
        Self {
            home,
            rendezvous,
            address,
            launch,
        }
    }

    /// An election whose deadline has already passed.
    fn late_election(&self) -> Election<'_> {
        self.election_until(crate::clock::real_now() - Duration::from_millis(1))
    }

    fn election_until(&self, deadline: std::time::Instant) -> Election<'_> {
        Election {
            rendezvous: &self.rendezvous,
            address: &self.address,
            build: BUILD,
            spawn: SpawnParams {
                launch: &self.launch,
                build: BUILD,
                run_dir: &self.rendezvous.run_dir,
                vibe_home: self.home.path(),
                cwd: self.home.path(),
            },
            deadline,
        }
    }
}

const SUN_PATH_MAX: usize = 104;

#[test]
fn the_fixture_socket_path_fits_the_macos_sun_path_limit() {
    let fixture = Fixture::new();
    let socket = fixture.rendezvous.socket();
    assert!(
        socket.as_os_str().len() < SUN_PATH_MAX,
        "{} is {} bytes",
        socket.display(),
        socket.as_os_str().len()
    );
}

#[tokio::test(flavor = "current_thread")]
async fn nothing_is_started_once_the_deadline_has_passed() {
    let fixture = Fixture::new();
    assert_eq!(
        find_or_start(&fixture.late_election()).await.err(),
        Some(FallbackReason::NotResponding)
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_server_that_answers_is_found_once_the_deadline_has_passed() {
    let fixture = Fixture::new();
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    let server = async {
        let (stream, _) = listener.accept().await.unwrap();
        let mut stream = BufReader::new(stream);
        let mut hello = String::new();
        stream.read_line(&mut hello).await.unwrap();
        let answer = b"{\"vibeHello\":1,\"ok\":true,\"pid\":1}\n";
        stream.get_mut().write_all(answer).await.unwrap();
        // Held open until the search is done with it.
        stream
    };
    let election = fixture.late_election();
    let search = async {
        let found = find_or_start(&election).await;
        assert!(matches!(found, Ok(ref found) if !found.spawned));
    };
    // A search that gives up never connects, and the server would wait for it forever.
    tokio::time::timeout(Duration::from_secs(5), async {
        tokio::join!(server, search)
    })
    .await
    .expect("the search connects");
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_spawn_lock_that_cannot_be_opened_is_not_reported_as_a_stuck_server() {
    let fixture = Fixture::new();
    // Bound but never accepting: the hello goes unanswered.
    let _listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    std::fs::create_dir(fixture.rendezvous.spawn_lock()).unwrap();
    assert!(matches!(
        find_or_start(&fixture.late_election()).await,
        Err(FallbackReason::RunDirRejected(_))
    ));
}

#[tokio::test(flavor = "current_thread")]
async fn a_stuck_server_is_left_by_the_deadline_when_it_comes_before_the_hello_timeout() {
    let fixture = Fixture::new();
    // Bound but never accepting: the hello goes unanswered.
    let _listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    let election = fixture.election_until(crate::clock::real_now() + Duration::from_millis(300));
    let found = tokio::time::timeout(Duration::from_secs(5), find_or_start(&election))
        .await
        .expect("left by the deadline, not after the hello timeout");
    assert_eq!(found.err(), Some(FallbackReason::NotResponding));
}

/// A server on the fixture's socket that answers each connection's hello with the next of
/// `answers`, and returns how many hellos it heard.
async fn answer_hellos(listener: &UnixListener, answers: &[&str]) -> usize {
    let mut heard = 0;
    let mut held = Vec::new();
    for answer in answers {
        let (stream, _) = listener.accept().await.unwrap();
        let mut stream = BufReader::new(stream);
        let mut hello = String::new();
        stream.read_line(&mut hello).await.unwrap();
        heard += 1;
        stream
            .get_mut()
            .write_all(format!("{answer}\n").as_bytes())
            .await
            .unwrap();
        // Held open until the search is done with it.
        held.push(stream);
    }
    heard
}

const OVERLOADED: &str = r#"{"vibeHello":1,"ok":false,"error":"overloaded"}"#;
const OK: &str = r#"{"vibeHello":1,"ok":true,"pid":1}"#;

#[tokio::test(flavor = "current_thread")]
async fn an_overloaded_server_is_asked_once_more_before_the_fallback() {
    let fixture = Fixture::new();
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    let election = fixture.election_until(crate::clock::real_now() + Duration::from_secs(10));
    let started = crate::clock::real_now();
    let (heard, found) = tokio::time::timeout(Duration::from_secs(5), async {
        tokio::join!(
            answer_hellos(&listener, &[OVERLOADED, OK]),
            find_or_start(&election)
        )
    })
    .await
    .expect("the retry connects");
    assert_eq!(heard, 2);
    assert!(matches!(found, Ok(ref found) if !found.spawned));
    assert!(crate::clock::real_now() - started >= OVERLOADED_RETRY_PAUSE);
}

#[tokio::test(flavor = "current_thread")]
async fn a_server_still_overloaded_after_the_retry_leaves_the_cli_with_overloaded() {
    let fixture = Fixture::new();
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    let election = fixture.election_until(crate::clock::real_now() + Duration::from_secs(10));
    // A third connect would wait for a hello answer that never comes: the timeout fails it.
    let (heard, found) = tokio::time::timeout(Duration::from_secs(5), async {
        tokio::join!(
            answer_hellos(&listener, &[OVERLOADED, OVERLOADED]),
            find_or_start(&election)
        )
    })
    .await
    .expect("no third connect");
    assert_eq!(heard, 2);
    assert_eq!(
        found.err(),
        Some(FallbackReason::HelloRefused("overloaded".into()))
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_refusal_about_this_cli_is_not_retried() {
    let fixture = Fixture::new();
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    let election = fixture.election_until(crate::clock::real_now() + Duration::from_secs(10));
    const REFUSED: &str =
        r#"{"vibeHello":1,"ok":false,"error":"not_allowed","reason":"not_vibe_cli"}"#;
    let (heard, found) = tokio::time::timeout(Duration::from_secs(5), async {
        tokio::join!(
            answer_hellos(&listener, &[REFUSED]),
            find_or_start(&election)
        )
    })
    .await
    .expect("refused at once");
    assert_eq!(heard, 1);
    assert_eq!(
        found.err(),
        Some(FallbackReason::HelloRefused("not_vibe_cli".into()))
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_check_that_failed_is_not_retried() {
    // The same check would fail again: unlike `overloaded`, it is not asked twice.
    let fixture = Fixture::new();
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    let election = fixture.election_until(crate::clock::real_now() + Duration::from_secs(10));
    const CHECK_FAILED: &str = r#"{"vibeHello":1,"ok":false,"error":"check_failed"}"#;
    let (heard, found) = tokio::time::timeout(Duration::from_secs(5), async {
        tokio::join!(
            answer_hellos(&listener, &[CHECK_FAILED]),
            find_or_start(&election)
        )
    })
    .await
    .expect("refused at once");
    assert_eq!(heard, 1);
    assert_eq!(
        found.err(),
        Some(FallbackReason::HelloRefused("check_failed".into()))
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_check_that_timed_out_is_not_retried() {
    // The server already took its whole hello timeout: asking again costs as much once more.
    let fixture = Fixture::new();
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    let election = fixture.election_until(crate::clock::real_now() + Duration::from_secs(10));
    const TIMED_OUT: &str = r#"{"vibeHello":1,"ok":false,"error":"check_timed_out"}"#;
    let (heard, found) = tokio::time::timeout(Duration::from_secs(5), async {
        tokio::join!(
            answer_hellos(&listener, &[TIMED_OUT]),
            find_or_start(&election)
        )
    })
    .await
    .expect("refused at once");
    assert_eq!(heard, 1);
    assert_eq!(
        found.err(),
        Some(FallbackReason::HelloRefused("check_timed_out".into()))
    );
}

#[tokio::test(flavor = "current_thread")]
async fn an_overloaded_server_is_not_asked_again_past_the_deadline() {
    let fixture = Fixture::new();
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    let election = fixture.late_election();
    let (heard, found) = tokio::time::timeout(Duration::from_secs(5), async {
        tokio::join!(
            answer_hellos(&listener, &[OVERLOADED]),
            find_or_start(&election)
        )
    })
    .await
    .expect("refused at once");
    assert_eq!(heard, 1);
    assert_eq!(
        found.err(),
        Some(FallbackReason::HelloRefused("overloaded".into()))
    );
}

#[test]
fn the_retry_pause_is_between_one_and_two_base_pauses() {
    for _ in 0..100 {
        let pause = overloaded_retry_pause();
        assert!(pause >= OVERLOADED_RETRY_PAUSE && pause <= OVERLOADED_RETRY_PAUSE * 2);
    }
}

#[tokio::test(flavor = "current_thread")]
async fn a_retry_left_unanswered_by_the_deadline_still_says_overloaded() {
    let fixture = Fixture::new();
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    // Room for the pause (at most 1 s), not for the server to answer the retry.
    let election = fixture.election_until(crate::clock::real_now() + Duration::from_millis(1500));
    let server = async {
        let mut held = Vec::new();
        for answer in [Some(OVERLOADED), None] {
            let (stream, _) = listener.accept().await.unwrap();
            let mut stream = BufReader::new(stream);
            let mut hello = String::new();
            stream.read_line(&mut hello).await.unwrap();
            if let Some(answer) = answer {
                let line = format!("{answer}\n");
                stream.get_mut().write_all(line.as_bytes()).await.unwrap();
            }
            held.push(stream);
        }
        held
    };
    let search = async {
        // The server holds the retried hello until the search is done.
        let found = find_or_start(&election).await;
        assert_eq!(
            found.err(),
            Some(FallbackReason::HelloRefused("overloaded".into()))
        );
    };
    tokio::time::timeout(Duration::from_secs(5), async {
        let (_held, ()) = tokio::join!(server, search);
    })
    .await
    .expect("the retry ends by the deadline");
}

// Paused: the retried hello's full 15 s hello timeout passes at once.
#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_retry_unanswered_for_a_full_hello_timeout_is_a_server_not_responding() {
    let fixture = Fixture::new();
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    // Room for the pause and a full hello timeout: only a stuck server leaves it unanswered.
    let election = fixture.election_until(crate::clock::real_now() + Duration::from_secs(60));
    let server = async {
        let mut held = Vec::new();
        for answer in [Some(OVERLOADED), None] {
            let (stream, _) = listener.accept().await.unwrap();
            let mut stream = BufReader::new(stream);
            let mut hello = String::new();
            stream.read_line(&mut hello).await.unwrap();
            if let Some(answer) = answer {
                let line = format!("{answer}\n");
                stream.get_mut().write_all(line.as_bytes()).await.unwrap();
            }
            held.push(stream);
        }
        held
    };
    let (held, found) = tokio::time::timeout(Duration::from_secs(60), async {
        tokio::join!(server, find_or_start(&election))
    })
    .await
    .expect("the retried hello times out");
    // The retry was sent, and its silence reads as a stuck server, with its `--force` hint.
    assert_eq!(held.len(), 2);
    assert_eq!(found.err(), Some(FallbackReason::NotResponding));
}

#[test]
fn a_server_restarted_under_the_source_or_installed_launchers_is_ours_and_no_deeper_one_is() {
    // Source: child 40 uv.exe <- 41 trampoline <- 42 venv python.exe <- 43 first <- 44 server.
    let source = HashMap::from([(45, 44), (44, 43), (43, 42), (42, 41), (41, 40), (40, 1)]);
    let in_source = |pid: u32| source.get(&pid).copied();
    assert!(descends_from(44, 40, LAUNCHER_DEPTH, in_source));
    // Installed: the CLI's child 50 (the trampoline) <- 51 <- 52 (first) <- 53 (server).
    let installed = HashMap::from([(53, 52), (52, 51), (51, 50), (50, 1)]);
    let in_installed = |pid: u32| installed.get(&pid).copied();
    assert!(descends_from(53, 50, LAUNCHER_DEPTH, in_installed));
    // One process deeper, or another CLI's child: not this CLI's server.
    assert!(!descends_from(45, 40, LAUNCHER_DEPTH, in_source));
    assert!(!descends_from(44, 50, LAUNCHER_DEPTH, in_source));
}

mod stuck;
