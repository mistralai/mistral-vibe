//! Replacing a stuck shared server: the CLI only tells the new server, which retires it.

use std::os::unix::fs::MetadataExt;
use std::os::unix::io::AsRawFd;
use std::time::{Duration, SystemTime};

use tokio::net::UnixListener;

use super::{find_or_start, Fixture};
use crate::clock;
use crate::server::Launch;
use crate::shared_server::elect::stuck::REBIND_POLL;
use crate::shared_server::heartbeat::STUCK_AFTER;
use crate::shared_server::hello::HELLO_TIMEOUT;
use crate::shared_server::outcome::FallbackReason;

fn touch_at(path: &std::path::Path, at: SystemTime) {
    use std::os::unix::ffi::OsStrExt;
    let since = at.duration_since(std::time::UNIX_EPOCH).unwrap();
    let time = libc::timespec {
        tv_sec: since.as_secs() as libc::time_t,
        tv_nsec: 0,
    };
    let path = std::ffi::CString::new(path.as_os_str().as_bytes()).unwrap();
    // SAFETY: a NUL-terminated path and two timespecs.
    let done = unsafe {
        libc::utimensat(
            libc::AT_FDCWD,
            path.as_ptr(),
            [time, time].as_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    assert_eq!(done, 0);
}

struct Server {
    _listener: UnixListener,
    _lock: std::fs::File,
    lock_inode: u64,
}

fn server_untouched_for(fixture: &Fixture, untouched_for: Duration) -> Server {
    let listener = UnixListener::bind(fixture.rendezvous.socket()).unwrap();
    touch_at(
        &fixture.rendezvous.socket(),
        SystemTime::now() - untouched_for,
    );
    let lock = std::fs::File::create(fixture.rendezvous.server_lock()).unwrap();
    // SAFETY: a descriptor this test owns.
    assert_eq!(
        unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) },
        0
    );
    let lock_inode = lock.metadata().unwrap().ino();
    Server {
        _listener: listener,
        _lock: lock,
        lock_inode,
    }
}

fn server_lock_inode(fixture: &Fixture) -> Option<u64> {
    std::fs::metadata(fixture.rendezvous.server_lock())
        .ok()
        .map(|meta| meta.ino())
}

fn election_in_a_minute(fixture: &Fixture) -> super::Election<'_> {
    fixture.election_until(clock::real_now() + Duration::from_secs(60))
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_stuck_server_keeps_its_lock_when_its_replacement_cannot_start() {
    let fixture = Fixture::new();
    let stuck = server_untouched_for(&fixture, Duration::from_secs(600));
    let found = find_or_start(&election_in_a_minute(&fixture)).await;
    assert!(
        matches!(found, Err(FallbackReason::SpawnFailed(..))),
        "a start was attempted: {:?}",
        found.err()
    );
    assert_eq!(server_lock_inode(&fixture), Some(stuck.lock_inode));
    assert!(fixture.rendezvous.socket().exists());
}

const TOLD_TO_REPLACE: &str =
    r#"[ "$VIBE_SHARED_APP_SERVER_REPLACE_STUCK_MS" = 120000 ] && exit 3; exit 4"#;

fn shell(fixture: &mut Fixture, script: &str) {
    fixture.launch = Launch {
        program: "/bin/sh".into(),
        args: vec!["-c".into(), script.into()],
        cwd: None,
    };
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_replacement_is_told_the_stuck_age_and_the_cli_removes_nothing() {
    let mut fixture = Fixture::new();
    shell(&mut fixture, TOLD_TO_REPLACE);
    let stuck = server_untouched_for(&fixture, Duration::from_secs(600));
    let found = find_or_start(&election_in_a_minute(&fixture)).await;
    assert_eq!(found.err(), Some(FallbackReason::ServerExited(Some(3))));
    assert_eq!(server_lock_inode(&fixture), Some(stuck.lock_inode));
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_replacement_its_checks_refuse_leaves_the_stuck_server_its_lock() {
    let mut fixture = Fixture::new();
    shell(&mut fixture, "exit 78");
    let stuck = server_untouched_for(&fixture, Duration::from_secs(600));
    let found = find_or_start(&election_in_a_minute(&fixture)).await;
    assert!(
        matches!(found, Err(FallbackReason::Refused(_))),
        "{:?}",
        found.err()
    );
    assert_eq!(server_lock_inode(&fixture), Some(stuck.lock_inode));
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_first_start_is_not_told_to_replace_anything() {
    let mut fixture = Fixture::new();
    shell(&mut fixture, TOLD_TO_REPLACE);
    let found = find_or_start(&election_in_a_minute(&fixture)).await;
    assert_eq!(found.err(), Some(FallbackReason::ServerExited(Some(4))));
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_slow_server_that_touched_its_socket_within_four_self_checks_keeps_its_place() {
    let fixture = Fixture::new();
    let slow = server_untouched_for(&fixture, STUCK_AFTER - Duration::from_secs(5));
    assert_eq!(
        find_or_start(&election_in_a_minute(&fixture)).await.err(),
        Some(FallbackReason::NotResponding)
    );
    assert_eq!(server_lock_inode(&fixture), Some(slow.lock_inode));
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_stuck_server_is_not_retired_once_the_deadline_has_passed() {
    let fixture = Fixture::new();
    let stuck = server_untouched_for(&fixture, Duration::from_secs(600));
    assert_eq!(
        find_or_start(&fixture.late_election()).await.err(),
        Some(FallbackReason::NotResponding)
    );
    assert_eq!(server_lock_inode(&fixture), Some(stuck.lock_inode));
}

const OK: &[u8] = b"{\"vibeHello\":1,\"ok\":true,\"pid\":1}\n";

fn stuck_then_rebound(
    fixture: &Fixture,
    rebind_after: usize,
    rebind_delay: Duration,
    answer_after: Duration,
) {
    use std::io::{BufRead, Write};
    use std::os::unix::net::UnixListener;
    let socket = fixture.rendezvous.socket();
    let stuck = UnixListener::bind(&socket).unwrap();
    touch_at(&socket, SystemTime::now() - Duration::from_secs(600));
    std::thread::spawn(move || {
        let mut held = Vec::new();
        for stream in stuck.incoming() {
            held.push(stream.unwrap());
            if held.len() == rebind_after {
                let socket = socket.clone();
                std::thread::spawn(move || {
                    std::thread::sleep(rebind_delay);
                    std::fs::remove_file(&socket).unwrap();
                    let replacement = UnixListener::bind(&socket).unwrap();
                    for stream in replacement.incoming() {
                        let stream = stream.unwrap();
                        std::thread::spawn(move || {
                            let mut reader = std::io::BufReader::new(&stream);
                            let mut hello = String::new();
                            if reader.read_line(&mut hello).is_ok() {
                                std::thread::sleep(answer_after);
                                let _ = (&stream).write_all(OK);
                            }
                            std::thread::park();
                        });
                    }
                });
            }
        }
    });
}

#[tokio::test(flavor = "current_thread")]
async fn a_cli_whose_hello_the_stuck_server_held_dials_the_replacement_that_rebound_meanwhile() {
    let fixture = Fixture::new();
    stuck_then_rebound(&fixture, 1, Duration::ZERO, Duration::ZERO);
    let election =
        fixture.election_until(clock::real_now() + HELLO_TIMEOUT + Duration::from_secs(10));
    let found = find_or_start(&election).await;
    assert!(
        matches!(found, Ok(ref found) if !found.spawned),
        "{:?}",
        found.err()
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_cli_waiting_on_another_clis_replacement_does_not_spend_its_deadline_on_the_stuck_socket()
{
    let fixture = Fixture::new();
    let _other_cli =
        crate::shared_server::run_dir::try_spawn_lock(&fixture.rendezvous.spawn_lock())
            .unwrap()
            .expect("the other CLI holds the spawn lock");
    stuck_then_rebound(&fixture, 2, Duration::ZERO, Duration::from_millis(1300));
    let began = clock::real_now();
    let election = fixture.election_until(began + HELLO_TIMEOUT + Duration::from_secs(10));
    let found = find_or_start(&election).await;
    let took = clock::real_now().duration_since(began);
    assert!(
        matches!(found, Ok(ref found) if !found.spawned),
        "{:?}",
        found.err()
    );
    assert!(
        took < HELLO_TIMEOUT + Duration::from_secs(5),
        "{took:?}: one hello timeout on the stuck socket, then short waits until the replacement"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_cli_on_a_long_wait_at_the_stuck_socket_dials_the_replacement_as_soon_as_it_binds() {
    let fixture = Fixture::new();
    let _other_cli =
        crate::shared_server::run_dir::try_spawn_lock(&fixture.rendezvous.spawn_lock())
            .unwrap()
            .expect("the other CLI holds the spawn lock");
    stuck_then_rebound(&fixture, 5, Duration::from_millis(300), Duration::ZERO);
    let began = clock::real_now();
    let election = fixture.election_until(began + HELLO_TIMEOUT + Duration::from_secs(20));
    let found = find_or_start(&election).await;
    let took = clock::real_now().duration_since(began);
    assert!(
        matches!(found, Ok(ref found) if !found.spawned),
        "{:?}",
        found.err()
    );
    let hello_waits_before_the_rebind = HELLO_TIMEOUT + Duration::from_secs(1 + 2 + 4);
    assert!(
        took < hello_waits_before_the_rebind + Duration::from_secs(3),
        "{took:?}: the CLI sat out its 8 s wait on the stuck socket after the replacement bound"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn an_answer_and_a_rebind_ready_in_the_same_poll_keep_the_answer() {
    use std::io::{BufRead, Write};
    use std::os::unix::net::UnixListener;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    let fixture = Fixture::new();
    let _other_cli =
        crate::shared_server::run_dir::try_spawn_lock(&fixture.rendezvous.spawn_lock())
            .unwrap()
            .expect("the other CLI holds the spawn lock");
    let socket = fixture.rendezvous.socket();
    let stuck = UnixListener::bind(&socket).unwrap();
    touch_at(&socket, SystemTime::now() - Duration::from_secs(600));
    let (hello_in, runtime_blocked) = (
        Arc::new(AtomicBool::new(false)),
        Arc::new(AtomicBool::new(false)),
    );
    let (heard, blocked) = (hello_in.clone(), runtime_blocked.clone());
    let (answered, rebound_and_answered) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let mut held = Vec::new();
        for stream in stuck.incoming() {
            let stream = stream.unwrap();
            if held.is_empty() {
                held.push(stream);
                continue;
            }
            let mut hello = String::new();
            std::io::BufReader::new(&stream)
                .read_line(&mut hello)
                .unwrap();
            heard.store(true, Ordering::SeqCst);
            while !blocked.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(5));
            }
            std::fs::remove_file(&socket).unwrap();
            let silent = UnixListener::bind(&socket).unwrap();
            (&stream).write_all(OK).unwrap();
            answered.send(()).unwrap();
            held.push(stream);
            for stream in silent.incoming() {
                held.push(stream.unwrap());
            }
            break;
        }
    });
    let block_once_the_hello_is_in = async {
        while !hello_in.load(Ordering::SeqCst) {
            clock::sleep_real(Duration::from_millis(5)).await;
        }
        runtime_blocked.store(true, Ordering::SeqCst);
        let blocked_at = clock::real_now();
        rebound_and_answered
            .recv_timeout(Duration::from_secs(30))
            .expect("the listener never rebound and answered");
        let rebind_poll_due = clock::real_now().duration_since(blocked_at);
        std::thread::sleep(REBIND_POLL.saturating_sub(rebind_poll_due));
    };
    let election =
        fixture.election_until(clock::real_now() + HELLO_TIMEOUT + Duration::from_secs(10));
    let (found, ()) = tokio::join!(find_or_start(&election), block_once_the_hello_is_in);
    assert!(
        matches!(found, Ok(ref found) if !found.spawned),
        "the answer that came with the rebind was dropped: {:?}",
        found.err()
    );
}
