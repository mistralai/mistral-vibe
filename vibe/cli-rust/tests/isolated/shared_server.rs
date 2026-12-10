//! Find, elect and start the shared app server against a fake one: spawn, share, refusals, drain, fallback.

use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::Value;
use vibe_rs::shared_server::{
    connect, rendezvous_for, resolved_vibe_home, FallbackReason, Outcome,
};

use super::shared_server_fake::{self as fake, alive, kill_all, started, MODE_ENV};

pub(crate) const BUILD: &str = "3.2.0+r.0123456789ab";

#[test]
#[ignore]
fn fake_shared_server() {
    fake::serve();
}

/// A CLI that connects, writes the server's pid, then waits to be killed.
#[test]
#[ignore]
fn cli_that_connects() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    runtime.block_on(async {
        let attempted = connect(&fake::launch(&test_name!("fake_shared_server")), BUILD, "/").await;
        let pid = attempted.connection.unwrap().client.server_pid().unwrap();
        let home = resolved_vibe_home().unwrap();
        std::fs::write(home.join("cli-saw"), pid.to_string()).unwrap();
        vibe_rs::clock::sleep_real(Duration::from_secs(60)).await;
    });
}

/// A short Vibe home under `/tmp`, so the socket stays in `$VIBE_HOME/run`; fakes die with it.
pub(crate) struct Home(#[allow(dead_code)] tempfile::TempDir);

impl Home {
    pub(crate) fn new(mode: &str) -> Self {
        let dir = tempfile::Builder::new()
            .prefix("vs")
            .tempdir_in("/tmp")
            .unwrap();
        std::env::set_var("VIBE_HOME", dir.path());
        std::env::set_var(MODE_ENV, mode);
        Self(dir)
    }

    pub(crate) fn path(&self) -> PathBuf {
        resolved_vibe_home().unwrap()
    }
}

impl Drop for Home {
    fn drop(&mut self) {
        kill_all(&self.path());
    }
}

/// The fake server, run as this module's helper test.
pub(crate) fn fake_launch() -> vibe_rs::server::Launch {
    fake::launch(&test_name!("fake_shared_server"))
}

pub(crate) async fn attempt() -> vibe_rs::shared_server::Attempted {
    connect(&fake_launch(), BUILD, "/work").await
}

pub(crate) fn server_pid(attempted: &vibe_rs::shared_server::Attempted) -> u32 {
    attempted
        .connection
        .as_ref()
        .unwrap()
        .client
        .server_pid()
        .unwrap()
}

pub(crate) fn fallback(attempted: &vibe_rs::shared_server::Attempted) -> &FallbackReason {
    assert!(attempted.connection.is_none());
    match &attempted.report.outcome {
        Outcome::Fallback(reason) => reason,
        other => panic!("expected a fallback, got {other:?}"),
    }
}

#[tokio::test(flavor = "current_thread")]
async fn first_cli_starts_the_server_detached_and_the_next_shares_it() {
    let home = Home::new("serve");
    let first = attempt().await;
    assert_eq!(first.report.outcome, Outcome::Spawned);
    let pid = server_pid(&first);
    // SAFETY: getsid only reads.
    assert_eq!(
        unsafe { libc::getsid(pid as i32) },
        pid as i32,
        "it leads its own session"
    );
    let second = attempt().await;
    assert_eq!(second.report.outcome, Outcome::Connected);
    assert_eq!(server_pid(&second), pid);
    assert_eq!(started(&home.path()).len(), 1);
    let init: Value = serde_json::from_str(
        &std::fs::read_to_string(home.path().join("initialize.json")).unwrap(),
    )
    .unwrap();
    assert_eq!(init["environment"]["cwd"], "/work");
    assert!(init["environment"]["vars"]["PATH"].is_string());
    assert!(init["environment"]["vars"]
        .get("VIBE_APP_SERVER_BUILD")
        .is_none());
}

#[tokio::test(flavor = "current_thread")]
async fn two_clis_at_once_end_on_one_server() {
    let home = Home::new("serve");
    let (a, b) = tokio::join!(attempt(), attempt());
    assert_eq!(server_pid(&a), server_pid(&b));
    let outcomes = [a.report.outcome, b.report.outcome];
    assert!(outcomes.contains(&Outcome::Spawned) && outcomes.contains(&Outcome::Connected));
    let alive_servers = started(&home.path())
        .into_iter()
        .filter(|pid| alive(*pid))
        .count();
    assert_eq!(alive_servers, 1);
}

#[tokio::test(flavor = "current_thread")]
async fn a_stale_socket_file_is_replaced_by_a_new_server() {
    let home = Home::new("serve");
    let rendezvous = rendezvous_for(BUILD, &home.path(), &unsafe { libc::geteuid() }.to_string());
    std::fs::create_dir_all(&rendezvous.run_dir).unwrap();
    use std::os::unix::fs::PermissionsExt;
    std::fs::set_permissions(&rendezvous.run_dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    drop(std::os::unix::net::UnixListener::bind(rendezvous.socket()).unwrap());
    assert!(rendezvous.socket().exists());
    assert_eq!(attempt().await.report.outcome, Outcome::Spawned);
}

#[tokio::test(flavor = "current_thread")]
async fn a_refusal_shows_the_servers_own_reason() {
    let home = Home::new("refuse");
    let attempted = attempt().await;
    assert_eq!(
        fallback(&attempted),
        &FallbackReason::Refused(Some("Error: Run directory refused by the fake".into()))
    );
    assert_eq!(
        attempted.report.fallback_line().unwrap(),
        "Using a private app server: the shared app server refused to start (Run directory refused by the fake)."
    );
    drop(home);
    let _home = Home::new("refuse_silent");
    assert_eq!(fallback(&attempt().await), &FallbackReason::Refused(None));
}

#[tokio::test(flavor = "current_thread")]
async fn hello_and_initialize_errors_fall_back() {
    let home = Home::new("mismatch");
    assert_eq!(
        fallback(&attempt().await),
        &FallbackReason::HelloRefused("build_mismatch".into())
    );
    drop(home);
    let _home = Home::new("init_error");
    assert!(matches!(
        fallback(&attempt().await),
        FallbackReason::InitializeFailed(detail) if detail.contains("extra fields")
    ));
}

#[tokio::test(flavor = "current_thread")]
async fn a_failed_initialize_hangs_up() {
    let home = Home::new("init_error");
    let attempted = attempt().await;
    assert!(matches!(
        fallback(&attempted),
        FallbackReason::InitializeFailed(_)
    ));
    let closed = home.path().join("fake-closed");
    for _ in 0..100 {
        if closed.exists() {
            return;
        }
        vibe_rs::clock::sleep_real(std::time::Duration::from_millis(50)).await;
    }
    panic!("the connection stayed open on the shared server");
}

#[tokio::test(flavor = "current_thread")]
async fn a_loose_run_dir_falls_back_untouched() {
    let home = Home::new("serve");
    let run = home.path().join("run");
    std::fs::create_dir(&run).unwrap();
    use std::os::unix::fs::PermissionsExt;
    std::fs::set_permissions(&run, std::fs::Permissions::from_mode(0o755)).unwrap();
    assert!(matches!(
        fallback(&attempt().await),
        FallbackReason::RunDirRejected(detail) if detail.ends_with("has mode 755, not 700")
    ));
    assert!(started(&home.path()).is_empty());
}

#[tokio::test(flavor = "current_thread")]
async fn the_server_outlives_a_killed_cli() {
    let home = Home::new("serve");
    let mut cli = crate::common::self_exec::self_command(&test_name!("cli_that_connects"))
        .spawn()
        .unwrap();
    let saw = home.path().join("cli-saw");
    let pid = wait_for(&saw).await;
    // SAFETY: the CLI process this test started.
    unsafe { libc::kill(cli.id() as i32, libc::SIGKILL) };
    cli.wait().unwrap();
    vibe_rs::clock::sleep_real(Duration::from_millis(300)).await;
    assert!(alive(pid as i32), "the server survived its CLI");
    let next = attempt().await;
    assert_eq!(next.report.outcome, Outcome::Connected);
    assert_eq!(server_pid(&next), pid);
}

async fn wait_for(path: &Path) -> u32 {
    for _ in 0..200 {
        if let Ok(text) = std::fs::read_to_string(path) {
            if let Ok(pid) = text.parse() {
                return pid;
            }
        }
        vibe_rs::clock::sleep_real(Duration::from_millis(50)).await;
    }
    panic!("the CLI never connected");
}
