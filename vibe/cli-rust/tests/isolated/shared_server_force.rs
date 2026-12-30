//! `vibe stop --force` ends only the registered pid of a server that does not answer, SIGKILL last.
#![cfg(unix)]

use std::fs::File;
use std::os::fd::AsRawFd;
use std::os::unix::process::CommandExt;
use std::process::{Child, Command};
use std::time::Duration;

use serde_json::json;
use vibe_rs::shared_server::hello::SharedSession;
use vibe_rs::shared_server::registry::Host;
use vibe_rs::shared_server::status::Scope;
use vibe_rs::shared_server::stop::{stop, StopOptions, StopTimings};

const TIMINGS: StopTimings = StopTimings {
    exit: Duration::from_millis(200),
    term: Duration::from_millis(500),
    kill: Duration::from_secs(5),
};

/// A server stand-in that never answers: after `setup`, it sleeps with the registration's lock
/// as fd 3, so the lock is free once the process is gone.
fn silent_server(dir: &std::path::Path, setup: &str) -> Child {
    let ready = dir.join("ready");
    let script = format!("{setup} : > '{}'; exec sleep 60", ready.display());
    let registry = dir.join("app-servers");
    std::fs::create_dir_all(&registry).unwrap();
    let lock = File::create(registry.join("s.lock")).unwrap();
    // SAFETY: `lock` is open.
    assert_eq!(
        unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) },
        0
    );
    let fd = lock.as_raw_fd();
    let mut command = Command::new("/bin/sh");
    command.args(["-c", &script]);
    // SAFETY: dup2 is async-signal-safe; the child keeps the locked file open as fd 3.
    unsafe {
        command.pre_exec(move || match libc::dup2(fd, 3) {
            -1 => Err(std::io::Error::last_os_error()),
            _ => Ok(()),
        });
    }
    let child = command.spawn().unwrap();
    drop(lock);
    let registration = json!({
        "process_id": child.id(), "port": 1, "token": "t", "role": "cli-shared", "build": "b",
        "endpoint": dir.join("none.sock"), "startedAt": 0, "machineId": "M", "bootId": "B",
    });
    std::fs::write(registry.join("s.json"), registration.to_string()).unwrap();
    while !ready.exists() {
        std::thread::sleep(Duration::from_millis(10));
    }
    child
}

fn scope(dir: &std::path::Path) -> Scope {
    Scope {
        registry: dir.join("app-servers"),
        host: Host {
            machine_id: "M".into(),
            boot_id: "B".into(),
        },
        build: String::new(),
    }
}

async fn run(dir: &std::path::Path, force: bool) -> (bool, String) {
    let mut confirm = |_: &[SharedSession]| true;
    let mut out = Vec::new();
    let options = StopOptions { yes: false, force };
    let stopped = stop(&scope(dir), options, TIMINGS, &mut confirm, &mut out)
        .await
        .unwrap();
    (stopped, String::from_utf8(out).unwrap())
}

#[tokio::test]
async fn force_ends_a_silent_server_with_sigterm() {
    let dir = tempfile::tempdir().unwrap();
    let mut server = silent_server(dir.path(), "");

    let (stopped, out) = run(dir.path(), true).await;

    assert!(stopped, "{out}");
    assert!(out.contains("is not taking connections"), "{out}");
    assert!(
        out.contains(&format!("Sent SIGTERM to pid {}.", server.id())),
        "{out}"
    );
    assert!(!out.contains("SIGKILL"), "{out}");
    assert!(server.wait().unwrap().code().is_none());
}

#[tokio::test]
async fn force_sends_sigkill_when_sigterm_is_ignored() {
    let dir = tempfile::tempdir().unwrap();
    let mut server = silent_server(dir.path(), "trap '' TERM;");

    let (stopped, out) = run(dir.path(), true).await;

    assert!(stopped, "{out}");
    assert!(out.contains("Sent SIGTERM"), "{out}");
    assert!(
        out.contains(&format!("Sent SIGKILL to pid {}.", server.id())),
        "{out}"
    );
    assert!(server.wait().is_ok());
}

#[tokio::test]
async fn without_force_a_silent_server_is_left_alone() {
    let dir = tempfile::tempdir().unwrap();
    let mut server = silent_server(dir.path(), "");

    let (stopped, out) = run(dir.path(), false).await;

    assert!(!stopped);
    assert!(
        out.contains("`vibe stop --force` ends its process."),
        "{out}"
    );
    assert!(server.try_wait().unwrap().is_none());
    server.kill().unwrap();
    server.wait().unwrap();
}

#[tokio::test]
async fn force_ends_a_server_that_takes_the_stop_but_never_exits() {
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

    // A drain that hangs: the server answers the stop, then holds its lock forever.
    let dir = tempfile::tempdir().unwrap();
    let mut server = silent_server(dir.path(), "");
    let listener = tokio::net::UnixListener::bind(dir.path().join("none.sock")).unwrap();
    let answers = async move {
        let (stream, _) = listener.accept().await.unwrap();
        let mut stream = BufReader::new(stream);
        let mut line = String::new();
        stream.read_line(&mut line).await.unwrap();
        let reply = json!({"vibeHello": 1, "ok": true, "stopping": true, "sessions": []});
        let reply = format!("{reply}\n");
        stream.get_mut().write_all(reply.as_bytes()).await.unwrap();
        stream
    };

    let ((stopped, out), _stream) = tokio::join!(run(dir.path(), true), answers);

    assert!(stopped, "{out}");
    assert!(
        out.contains("accepted the stop but has not exited."),
        "{out}"
    );
    assert!(
        out.contains(&format!("Sent SIGTERM to pid {}.", server.id())),
        "{out}"
    );
    assert!(server.wait().unwrap().code().is_none());
}

#[tokio::test]
async fn force_signals_no_pid_a_refused_registry_names() {
    // A registration someone else put in a registry that is a link: its lock held, its pid
    // one of this user's processes.
    let dir = tempfile::tempdir().unwrap();
    let elsewhere = dir.path().join("elsewhere");
    std::fs::create_dir(&elsewhere).unwrap();
    let mut server = silent_server(&elsewhere, "");
    std::os::unix::fs::symlink(
        elsewhere.join("app-servers"),
        dir.path().join("app-servers"),
    )
    .unwrap();
    let mut confirm = |_: &[SharedSession]| true;
    let mut out = Vec::new();
    let options = StopOptions {
        yes: true,
        force: true,
    };

    let error = stop(&scope(dir.path()), options, TIMINGS, &mut confirm, &mut out)
        .await
        .unwrap_err();

    assert!(error.to_string().contains("symbolic link"), "{error}");
    assert!(!String::from_utf8(out).unwrap().contains("Sent SIG"));
    assert!(server.try_wait().unwrap().is_none());
    server.kill().unwrap();
    server.wait().unwrap();
}

/// A live process that holds no lock: what a reused pid looks like.
fn bystander() -> Child {
    Command::new("/bin/sleep").arg("60").spawn().unwrap()
}

fn register(dir: &std::path::Path, pid: u32, endpoint: &std::path::Path) -> std::path::PathBuf {
    let registry = dir.join("app-servers");
    std::fs::create_dir_all(&registry).unwrap();
    let registration = json!({
        "process_id": pid, "port": 1, "token": "t", "role": "cli-shared", "build": "b",
        "endpoint": endpoint, "startedAt": 0, "machineId": "M", "bootId": "B",
    });
    std::fs::write(registry.join("s.json"), registration.to_string()).unwrap();
    registry.join("s.lock")
}

#[tokio::test]
async fn a_lock_freed_after_the_failed_hello_means_no_signal() {
    let dir = tempfile::tempdir().unwrap();
    let mut other = bystander();
    let endpoint = dir.path().join("s.sock");
    let lock_path = register(dir.path(), other.id(), &endpoint);
    let lock = File::create(&lock_path).unwrap();
    // SAFETY: `lock` is open.
    assert_eq!(
        unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) },
        0
    );
    let listener = tokio::net::UnixListener::bind(&endpoint).unwrap();
    // The server exits as the hello arrives: its lock is freed, its pid may be reused.
    let exits = async move {
        let (connection, _) = listener.accept().await.unwrap();
        drop(lock);
        drop(connection);
    };

    let ((stopped, out), ()) = tokio::join!(run(dir.path(), true), exits);

    assert!(stopped, "{out}");
    assert!(
        out.contains("no longer holds its server lock: not signalling it."),
        "{out}"
    );
    assert!(!out.contains("Sent"), "{out}");
    assert!(other.try_wait().unwrap().is_none());
    other.kill().unwrap();
    other.wait().unwrap();
}

#[tokio::test]
async fn a_lock_that_cannot_be_probed_means_no_signal() {
    use std::os::unix::fs::PermissionsExt;

    // Root ignores file modes, so the lock would be probed normally.
    // SAFETY: geteuid has no preconditions.
    if unsafe { libc::geteuid() } == 0 {
        return;
    }
    let dir = tempfile::tempdir().unwrap();
    let mut other = bystander();
    let lock_path = register(dir.path(), other.id(), &dir.path().join("none.sock"));
    File::create(&lock_path).unwrap();
    std::fs::set_permissions(&lock_path, std::fs::Permissions::from_mode(0o000)).unwrap();

    let (stopped, out) = run(dir.path(), true).await;

    assert!(!stopped, "{out}");
    assert!(
        out.contains("cannot tell whether it still holds its server lock"),
        "{out}"
    );
    assert!(!out.contains("Sent"), "{out}");
    assert!(other.try_wait().unwrap().is_none());
    other.kill().unwrap();
    other.wait().unwrap();
}

#[tokio::test]
async fn a_hard_linked_lock_another_process_holds_means_no_signal() {
    let dir = tempfile::tempdir().unwrap();
    let mut other = bystander();
    let lock_path = register(dir.path(), other.id(), &dir.path().join("none.sock"));
    // Someone else's held lock, linked in as this registration's: it vouches for no pid.
    let elsewhere = dir.path().join("elsewhere.lock");
    let held = File::create(&elsewhere).unwrap();
    // SAFETY: `held` stays open until the end of the test.
    assert_eq!(
        unsafe { libc::flock(held.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) },
        0
    );
    std::fs::hard_link(&elsewhere, &lock_path).unwrap();

    let (stopped, out) = run(dir.path(), true).await;

    assert!(!stopped, "{out}");
    assert!(
        out.contains(&format!(
            "Not signalling pid {}: its lock has other hard links.",
            other.id()
        )),
        "{out}"
    );
    assert!(!out.contains("Sent"), "{out}");
    assert!(other.try_wait().unwrap().is_none());
    other.kill().unwrap();
    other.wait().unwrap();
}
