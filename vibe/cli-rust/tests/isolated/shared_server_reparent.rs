//! Regression tests for POSIX shared-server reparenting, zombie freedom, signals, and FD isolation.

#![cfg(unix)]

use std::io::{ErrorKind, Read};
use std::os::fd::{FromRawFd, OwnedFd};
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::Child;
use std::time::{Duration, Instant};

use vibe_rs::server::Launch;
use vibe_rs::shared_server::spawn::{self, DetachedChild, SpawnParams};
use vibe_rs::shared_server::{connect, descends_from, parent_pid, resolved_vibe_home, Outcome};

use super::shared_server::{attempt, server_pid, Home, BUILD};
use super::shared_server_fake::{self as fake, alive};

struct KillChild(Child);

impl Drop for KillChild {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

struct KillPid(i32);

impl Drop for KillPid {
    fn drop(&mut self) {
        unsafe { libc::kill(self.0, libc::SIGKILL) };
    }
}

#[test]
#[ignore]
fn cli_that_connects_and_checks_zombies() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    runtime.block_on(async {
        let attempted = connect(
            &fake::launch("shared_server::fake_shared_server"),
            BUILD,
            "/",
        )
        .await;
        let pid = attempted.connection.unwrap().client.server_pid().unwrap();
        assert_no_unreaped_children();
        let home = resolved_vibe_home().unwrap();
        let tmp = home.join("cli-saw.tmp");
        std::fs::write(&tmp, pid.to_string()).unwrap();
        std::fs::rename(&tmp, home.join("cli-saw")).unwrap();
        vibe_rs::clock::sleep_real(Duration::from_secs(60)).await;
    });
}

fn spawn_in(
    dir: &Path,
    cwd: &Path,
    program: &str,
    args: &[&str],
) -> std::io::Result<DetachedChild> {
    let launch = Launch {
        program: program.into(),
        args: args.iter().map(|s| (*s).to_owned()).collect(),
        cwd: None,
    };
    spawn::spawn_detached(&SpawnParams {
        launch: &launch,
        build: BUILD,
        run_dir: dir,
        vibe_home: dir,
        cwd,
    })
}

fn assert_no_unreaped_children() {
    let mut status: libc::c_int = 0;
    let rc = unsafe { libc::waitpid(-1, &mut status, libc::WNOHANG) };
    let errno = std::io::Error::last_os_error().raw_os_error();
    assert_eq!(rc, -1, "unexpected remaining child or zombie: {rc}");
    assert_eq!(errno, Some(libc::ECHILD));
}

fn wait_for_pid(path: &Path) -> u32 {
    for _ in 0..200 {
        if let Ok(text) = std::fs::read_to_string(path) {
            if let Ok(pid) = text.trim().parse() {
                return pid;
            }
        }
        std::thread::sleep(Duration::from_millis(25));
    }
    panic!("timed out waiting for pid at {}", path.display());
}

fn wait_for_reparent(pid: u32, forbidden_ancestors: &[u32]) {
    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        let not_descendant = forbidden_ancestors
            .iter()
            .all(|&ancestor| !descends_from(pid, ancestor, 64, parent_pid));
        #[cfg(target_os = "macos")]
        let reparented = not_descendant && parent_pid(pid) == Some(1);
        #[cfg(not(target_os = "macos"))]
        let reparented = not_descendant;
        if reparented {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "pid {pid} was not reparented off {forbidden_ancestors:?}; ppid={:?}",
            parent_pid(pid)
        );
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn make_pipe() -> (std::fs::File, std::fs::File) {
    let mut fds = [-1 as libc::c_int; 2];
    assert_eq!(unsafe { libc::pipe(fds.as_mut_ptr()) }, 0);
    unsafe {
        (
            std::fs::File::from(OwnedFd::from_raw_fd(fds[0])),
            std::fs::File::from(OwnedFd::from_raw_fd(fds[1])),
        )
    }
}

#[tokio::test(flavor = "current_thread")]
async fn spawned_server_reparents_off_live_spawning_cli_with_no_zombies() {
    let home = Home::new("serve");
    let mut cli = KillChild(
        crate::common::self_exec::self_command(&test_name!("cli_that_connects_and_checks_zombies"))
            .spawn()
            .unwrap(),
    );
    let cli_pid = cli.0.id();
    let server_pid = wait_for_pid(&home.path().join("cli-saw"));

    assert!(cli.0.try_wait().unwrap().is_none());
    assert!(alive(server_pid as i32));
    wait_for_reparent(server_pid, &[cli_pid, std::process::id()]);
    assert_eq!(
        unsafe { libc::getsid(server_pid as i32) },
        server_pid as i32
    );

    drop(cli);
    assert!(alive(server_pid as i32));
}

#[tokio::test(flavor = "current_thread")]
async fn in_process_spawn_leaves_no_zombies_and_reparents_off_cli() {
    let _home = Home::new("serve");
    let attempted = attempt().await;
    assert_eq!(attempted.report.outcome, Outcome::Spawned);
    let pid = server_pid(&attempted);

    wait_for_reparent(pid, &[std::process::id()]);
    assert_eq!(unsafe { libc::getsid(pid as i32) }, pid as i32);
    assert_no_unreaped_children();
}

#[test]
fn spawn_detached_does_not_leak_inherited_fds_even_with_over_256_open_fds() {
    let dir = tempfile::tempdir().unwrap();
    let mut extra_fds = Vec::new();
    for _ in 0..160 {
        extra_fds.push(make_pipe());
    }
    let (mut reader, writer) = make_pipe();
    let child = spawn_in(dir.path(), dir.path(), "/bin/sh", &["-c", "exec sleep 30"]).unwrap();
    let pid = child.id();
    let _guard = KillPid(pid as i32);

    drop(writer);
    let mut buf = [0u8; 1];
    assert_eq!(reader.read(&mut buf).unwrap(), 0);
    assert!(!descends_from(pid, std::process::id(), 64, parent_pid));

    spawn::reap_in_background(child);
    assert!(alive(pid as i32));
    wait_for_reparent(pid, &[std::process::id()]);
    assert_no_unreaped_children();
    drop(extra_fds);
}

#[tokio::test(flavor = "current_thread")]
async fn spawn_detached_survives_parent_signal_handlers_and_unblocks_signals_in_server() {
    let _sigterm =
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).unwrap();
    let _sigint =
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt()).unwrap();
    let _sighup = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::hangup()).unwrap();

    let mut blocked: libc::sigset_t = unsafe { std::mem::zeroed() };
    let mut saved: libc::sigset_t = unsafe { std::mem::zeroed() };
    unsafe {
        libc::sigemptyset(&mut blocked);
        libc::sigaddset(&mut blocked, libc::SIGTERM);
        assert_eq!(
            libc::pthread_sigmask(libc::SIG_BLOCK, &blocked, &mut saved),
            0
        );
    }

    let dir = tempfile::tempdir().unwrap();
    let mut child = spawn_in(dir.path(), dir.path(), "/bin/sh", &["-c", "exec sleep 30"]).unwrap();
    unsafe {
        libc::pthread_sigmask(libc::SIG_SETMASK, &saved, std::ptr::null_mut());
    }
    let pid = child.id();
    let _guard = KillPid(pid as i32);

    assert_eq!(child.try_wait().unwrap(), None);
    unsafe { libc::kill(pid as i32, libc::SIGTERM) };
    let status = child.wait().unwrap();
    assert!(!status.success());
    assert_no_unreaped_children();
}

fn write_file_mode(path: &Path, body: &str, mode: u32) {
    std::fs::write(path, body).unwrap();
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).unwrap();
}

fn assert_not_found(home: &Path, cwd: &Path, cmd: &str, args: &[&str]) {
    assert_eq!(
        spawn_in(home, cwd, cmd, args).err().unwrap().kind(),
        ErrorKind::NotFound
    );
}

#[test]
fn spawn_detached_reports_exec_and_cwd_failures_and_path_edge_cases() {
    let dir = tempfile::tempdir().unwrap();
    let missing = dir.path().join("does-not-exist").display().to_string();
    assert_not_found(dir.path(), dir.path(), &missing, &[]);
    assert_not_found(
        dir.path(),
        &dir.path().join("no-such-dir"),
        "/bin/sh",
        &["-c", "exit 0"],
    );

    let orig_path = std::env::var_os("PATH");
    write_file_mode(
        &dir.path().join("only-in-cwd"),
        "#!/bin/sh\nexit 0\n",
        0o700,
    );
    std::env::set_var("PATH", "");
    assert_not_found(dir.path(), dir.path(), "only-in-cwd", &[]);

    let first_dir = dir.path().join("first");
    let second_dir = dir.path().join("second");
    std::fs::create_dir(&first_dir).unwrap();
    std::fs::create_dir(&second_dir).unwrap();
    write_file_mode(&first_dir.join("probe-tool"), "#!/bin/sh\nexit 1\n", 0o600);
    write_file_mode(
        &second_dir.join("probe-tool"),
        "#!/bin/sh\nexit 75\n",
        0o700,
    );
    std::env::set_var(
        "PATH",
        format!("{}:{}", first_dir.display(), second_dir.display()),
    );
    let mut child = spawn_in(dir.path(), dir.path(), "probe-tool", &[]).unwrap();
    assert_eq!(
        child.wait().unwrap().code(),
        Some(spawn::EXIT_LOST_ELECTION)
    );
    if let Some(path) = orig_path {
        std::env::set_var("PATH", path);
    }
    assert_no_unreaped_children();
}

#[test]
fn spawn_detached_resolves_path_and_relays_exit_codes() {
    let dir = tempfile::tempdir().unwrap();
    for code in [spawn::EXIT_LOST_ELECTION, spawn::EXIT_REFUSED, 0] {
        let cmd = format!("exit {code}");
        let mut child = spawn_in(dir.path(), dir.path(), "sh", &["-c", &cmd]).unwrap();
        let status = child.wait().unwrap();
        assert_eq!(status.code(), Some(code));
        assert_eq!(child.try_wait().unwrap().and_then(|s| s.code()), Some(code));
    }
    let no_shebang = dir.path().join("no-shebang");
    write_file_mode(&no_shebang, "exit \"$1\"\n", 0o700);
    let path = no_shebang.display().to_string();
    let mut child = spawn_in(dir.path(), dir.path(), &path, &["78"]).unwrap();
    assert_eq!(child.wait().unwrap().code(), Some(spawn::EXIT_REFUSED));
    assert_no_unreaped_children();
}
