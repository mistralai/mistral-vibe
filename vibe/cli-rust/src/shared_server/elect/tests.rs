//! The election past its deadline.

use std::time::Duration;

use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixListener;

use super::{find_or_start, Election};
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
