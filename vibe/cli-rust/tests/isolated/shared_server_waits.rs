//! Waiting on the shared app server: one still starting, one stuck, one draining, a lost election.

use std::time::Duration;

use vibe_rs::shared_server::hello::HELLO_TIMEOUT;
use vibe_rs::shared_server::{rendezvous_for, run_dir, spawn, FallbackReason, Outcome};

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

async fn wait_until(ready: impl Fn() -> bool) {
    for _ in 0..200 {
        if ready() {
            return;
        }
        vibe_rs::clock::sleep_real(Duration::from_millis(50)).await;
    }
    panic!("never ready");
}
