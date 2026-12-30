//! Waiting on the shared app server: one still starting, one stuck, one draining, a lost election.

use std::time::Duration;

use vibe_rs::shared_server::hello::HELLO_TIMEOUT;
use vibe_rs::shared_server::{connect, rendezvous_for, run_dir, spawn, FallbackReason, Outcome};

use super::shared_server::{attempt, fake_launch, fallback, server_pid, Home, BUILD};
use super::shared_server_fake::{self as fake, alive, started};

#[tokio::test(flavor = "current_thread")]
async fn ok_then_end_of_stream_starts_a_new_server() {
    let home = Home::new("drain_once");
    let attempted = attempt().await;
    assert!(attempted.connection.is_some(), "{:?}", attempted.report);
    assert_eq!(started(&home.path()).len(), 2);
    let mut crash = attempted.connection.unwrap().crash_rx;
    assert!(
        !*crash.borrow_and_update(),
        "the drained server is no crash"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_running_server_that_never_answers_is_left_after_the_hello_timeout() {
    let home = Home::new("hang");
    // Already running, started by nobody waiting for it.
    let rendezvous = rendezvous_for(BUILD, &home.path(), &unsafe { libc::geteuid() }.to_string());
    run_dir::prepare(&rendezvous.run_dir, &home.path(), unsafe {
        libc::geteuid()
    })
    .unwrap();
    let launch = fake_launch();
    let child = spawn::spawn_detached(&spawn::SpawnParams {
        launch: &launch,
        build: BUILD,
        run_dir: &rendezvous.run_dir,
        vibe_home: &home.path(),
        cwd: &rendezvous.run_dir,
    })
    .unwrap();
    spawn::reap_in_background(child);
    wait_until(|| rendezvous.socket().exists()).await;
    let started_at = vibe_rs::clock::real_now();
    assert_eq!(fallback(&attempt().await), &FallbackReason::NotResponding);
    // Left after the plain hello timeout, not the start deadline.
    let waited = vibe_rs::clock::real_now().duration_since(started_at);
    assert!(
        waited < HELLO_TIMEOUT + Duration::from_secs(5),
        "{waited:?}"
    );
    assert_eq!(started(&home.path()).len(), 1, "no start of its own");
}

#[tokio::test(flavor = "current_thread")]
async fn a_server_slow_to_serve_after_listening_is_waited_for() {
    let home = Home::new("slow_start");
    let (a, b) = tokio::join!(attempt(), attempt());
    assert_eq!(server_pid(&a), server_pid(&b));
    let mut outcomes = [a.report.outcome, b.report.outcome];
    outcomes.sort_by_key(|outcome| format!("{outcome:?}"));
    assert_eq!(outcomes, [Outcome::Connected, Outcome::Spawned]);
    assert!(a.report.wait_ms >= fake::SLOW_START.as_millis() as u64);
    let alive_servers = started(&home.path())
        .into_iter()
        .filter(|pid| alive(*pid))
        .count();
    assert_eq!(alive_servers, 1);
}

#[tokio::test(flavor = "current_thread")]
async fn servers_that_always_close_before_initialize_are_given_up() {
    let home = Home::new("drain_always");
    assert_eq!(
        fallback(&attempt().await),
        &FallbackReason::ClosedBeforeInitialize
    );
    assert_eq!(started(&home.path()).len(), 3, "the first, then two more");
}

#[tokio::test(flavor = "current_thread")]
async fn a_lost_election_waits_then_starts_once_more() {
    use std::os::unix::io::AsRawFd;
    let home = Home::new("serve");
    let rendezvous = rendezvous_for(BUILD, &home.path(), &unsafe { libc::geteuid() }.to_string());
    vibe_rs::shared_server::run_dir::prepare(&rendezvous.run_dir, &home.path(), unsafe {
        libc::geteuid()
    })
    .unwrap();
    // A server still draining holds the lifetime lock for a while.
    let lock =
        std::fs::File::create(rendezvous.run_dir.join(format!("{}.lock", rendezvous.key))).unwrap();
    // SAFETY: a descriptor this test owns.
    assert_eq!(unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX) }, 0);
    let release = async {
        vibe_rs::clock::sleep_real(Duration::from_millis(1500)).await;
        drop(lock);
    };
    let (attempted, ()) = tokio::join!(attempt(), release);
    assert_eq!(attempted.report.outcome, Outcome::Spawned);
    assert_eq!(
        started(&home.path()).len(),
        2,
        "one lost (75), one more start won"
    );
    assert!(attempted.report.wait_ms >= 2000);
}

#[tokio::test(flavor = "current_thread")]
async fn a_stuck_server_is_retired_and_a_new_one_serves_while_it_keeps_running() {
    let home = Home::new("hang");
    let (_, stuck) = stuck_server(&home).await;
    std::env::set_var(fake::MODE_ENV, "serve");
    let attempted = attempt().await;
    assert_eq!(attempted.report.outcome, Outcome::Spawned);
    assert_ne!(server_pid(&attempted) as i32, stuck);
    assert!(alive(stuck), "the stuck server is retired, not killed");
    let next = attempt().await;
    assert_eq!(next.report.outcome, Outcome::Connected);
    assert_eq!(server_pid(&next), server_pid(&attempted));
}

#[tokio::test(flavor = "current_thread")]
async fn a_lost_election_while_replacing_a_stuck_server_retries_without_hanging_on_it() {
    let home = Home::new("hang");
    let (_, stuck) = stuck_server(&home).await;
    std::env::set_var(fake::MODE_ENV, "lost_once");
    let attempted = attempt().await;
    assert_eq!(attempted.report.outcome, Outcome::Spawned);
    assert_ne!(server_pid(&attempted) as i32, stuck);
    assert!(alive(stuck), "the stuck server is retired, not killed");
    assert_eq!(
        started(&home.path()).len(),
        3,
        "the stuck one, the one that lost the election, and the one that served"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_stuck_server_touching_its_socket_again_is_still_replaced_well_inside_the_deadline() {
    let home = Home::new("hang");
    let (rendezvous, stuck) = stuck_server(&home).await;
    std::env::set_var(fake::MODE_ENV, "lost_once");
    // Partway through the replacement, the stuck server's own self-check runs once more: its
    // socket's mtime and ctime change, even though it is still stuck (far past the threshold
    // either way, so this is not the stuck server recovering).
    let touch_again = async {
        vibe_rs::clock::sleep_real(Duration::from_secs(16)).await;
        age(&rendezvous.socket(), Duration::from_secs(300));
    };
    let started_at = vibe_rs::clock::real_now();
    let (attempted, ()) = tokio::join!(attempt(), touch_again);
    let elapsed = vibe_rs::clock::real_now().duration_since(started_at);
    assert_eq!(attempted.report.outcome, Outcome::Spawned);
    assert_ne!(server_pid(&attempted) as i32, stuck);
    assert!(alive(stuck), "the stuck server is retired, not killed");
    assert_eq!(
        started(&home.path()).len(),
        3,
        "the stuck one, the one that lost the election, and the one that served"
    );
    // Well under the 30 s `SPAWN_DEADLINE`: the touch must not cost a hello wait on its own.
    assert!(elapsed < Duration::from_secs(25), "{elapsed:?}");
}

#[tokio::test(flavor = "current_thread")]
async fn three_clis_racing_to_replace_a_stuck_server_all_reach_the_one_replacement() {
    let home = Home::new("hang");
    let (_, stuck) = stuck_server(&home).await;
    std::env::set_var(fake::MODE_ENV, "serve");
    let (first, second, third) = tokio::join!(attempt(), attempt(), attempt());
    let clis = [first, second, third];
    for cli in &clis {
        assert!(
            cli.connection.is_some(),
            "a CLI fell back: {:?}",
            cli.report.outcome
        );
    }
    let replacement = server_pid(&clis[0]);
    assert_ne!(replacement as i32, stuck);
    assert!(clis.iter().all(|cli| server_pid(cli) == replacement));
    let spawned = clis
        .iter()
        .filter(|cli| cli.report.outcome == Outcome::Spawned)
        .count();
    assert_eq!(spawned, 1, "exactly one CLI started the replacement");
    assert_eq!(
        started(&home.path()),
        vec![stuck, replacement as i32],
        "the stuck server and one replacement, nothing else"
    );
    assert!(alive(stuck), "the stuck server is retired, not killed");
}

#[tokio::test(flavor = "current_thread")]
async fn a_stuck_server_whose_replacement_cannot_start_keeps_its_lock() {
    use std::os::unix::fs::MetadataExt;
    let home = Home::new("hang");
    let (rendezvous, stuck) = stuck_server(&home).await;
    let lock = std::fs::metadata(rendezvous.server_lock()).unwrap().ino();
    let missing = vibe_rs::server::Launch {
        program: home.path().join("no-such-server").display().to_string(),
        args: Vec::new(),
        cwd: None,
    };
    let attempted = connect(&missing, BUILD, "/work").await;
    assert!(matches!(
        fallback(&attempted),
        FallbackReason::SpawnFailed(..)
    ));
    assert_eq!(
        std::fs::metadata(rendezvous.server_lock()).unwrap().ino(),
        lock
    );
    assert!(alive(stuck));
    assert_eq!(started(&home.path()), vec![stuck]);
}

#[tokio::test(flavor = "current_thread")]
async fn a_stuck_server_whose_replacement_is_refused_keeps_its_lock() {
    use std::os::unix::fs::MetadataExt;
    let home = Home::new("hang");
    let (rendezvous, stuck) = stuck_server(&home).await;
    let lock = std::fs::metadata(rendezvous.server_lock()).unwrap().ino();
    std::env::set_var(fake::MODE_ENV, "refuse");
    let attempted = attempt().await;
    assert!(matches!(fallback(&attempted), FallbackReason::Refused(_)));
    assert_eq!(
        std::fs::metadata(rendezvous.server_lock()).unwrap().ino(),
        lock
    );
    assert!(alive(stuck));
}

#[tokio::test(flavor = "current_thread")]
async fn a_slow_server_answering_near_the_hello_timeout_keeps_its_place_despite_an_old_socket() {
    use std::os::unix::fs::MetadataExt;
    let home = Home::new("slow_answer");
    let (rendezvous, slow) = stuck_server(&home).await;
    let lock = std::fs::metadata(rendezvous.server_lock()).unwrap().ino();
    let attempted = attempt().await;
    assert_eq!(attempted.report.outcome, Outcome::Connected);
    assert_eq!(server_pid(&attempted) as i32, slow);
    assert!(attempted.report.wait_ms >= fake::SLOW_ANSWER.as_millis() as u64);
    assert_eq!(
        std::fs::metadata(rendezvous.server_lock()).unwrap().ino(),
        lock
    );
    assert_eq!(started(&home.path()), vec![slow]);
}

async fn stuck_server(home: &Home) -> (run_dir::Rendezvous, i32) {
    let euid = unsafe { libc::geteuid() };
    let rendezvous = rendezvous_for(BUILD, &home.path(), &euid.to_string());
    run_dir::prepare(&rendezvous.run_dir, &home.path(), euid).unwrap();
    let launch = fake_launch();
    let child = spawn::spawn_detached(&spawn::SpawnParams {
        launch: &launch,
        build: BUILD,
        run_dir: &rendezvous.run_dir,
        vibe_home: &home.path(),
        cwd: &rendezvous.run_dir,
    })
    .unwrap();
    spawn::reap_in_background(child);
    wait_until(|| rendezvous.socket().exists()).await;
    let stuck = started(&home.path())[0];
    age(&rendezvous.socket(), Duration::from_secs(600));
    (rendezvous, stuck)
}

fn age(path: &std::path::Path, by: Duration) {
    use std::os::unix::ffi::OsStrExt;
    let at = std::time::SystemTime::now() - by;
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

async fn wait_until(ready: impl Fn() -> bool) {
    for _ in 0..200 {
        if ready() {
            return;
        }
        vibe_rs::clock::sleep_real(Duration::from_millis(50)).await;
    }
    panic!("never ready");
}
