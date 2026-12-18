//! A size read on a lost terminal reports the terminal's own error and runs no `tput`.

#![cfg(unix)]

use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Output, Stdio};
use std::time::{Duration, Instant};

const MARKER_ENV: &str = "VIBE_TEST_TPUT_MARKER";
const RESULT_ENV: &str = "VIBE_TEST_SIZE_RESULT";
/// Set for a hangup run: the probe draws on its stdin terminal and says when it is ready.
const READY_ENV: &str = "VIBE_TEST_SIZE_READY";

#[test]
fn size_without_a_terminal_reports_the_ioctl_error() {
    let dir = tempfile::tempdir().unwrap();
    let mut command = probe_command(dir.path());
    command.stdin(Stdio::null());
    unsafe {
        command.pre_exec(|| match libc::setsid() {
            -1 => Err(std::io::Error::last_os_error()),
            _ => Ok(()),
        });
    }
    let output = command.output().unwrap();
    let (size, window) = probe_result(dir.path(), &output);
    assert_ne!(window, "None", "the probe has a terminal");
    assert_eq!(size, window);
}

/// Linux only: a hung-up macOS pty still answers TIOCGWINSZ.
#[cfg(target_os = "linux")]
#[test]
fn size_on_a_hung_up_terminal_reports_its_error() {
    use std::fs::File;
    use std::os::fd::FromRawFd;

    let dir = tempfile::tempdir().unwrap();
    let (mut master, mut slave) = (-1, -1);
    let opened = unsafe {
        libc::openpty(
            &mut master,
            &mut slave,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    };
    assert_eq!(opened, 0);
    // The probe must not inherit the master, or closing ours hangs nothing up.
    assert_eq!(
        unsafe { libc::fcntl(master, libc::F_SETFD, libc::FD_CLOEXEC) },
        0
    );
    let (master, slave) = unsafe { (File::from_raw_fd(master), File::from_raw_fd(slave)) };
    let ready = dir.path().join("ready");
    let mut command = probe_command(dir.path());
    command.stdin(Stdio::from(slave)).env(READY_ENV, &ready);
    unsafe {
        command.pre_exec(|| {
            if libc::setsid() == -1 || libc::ioctl(0, libc::TIOCSCTTY as _, 0) == -1 {
                return Err(std::io::Error::last_os_error());
            }
            libc::signal(libc::SIGHUP, libc::SIG_IGN);
            Ok(())
        });
    }
    let child = command.spawn().unwrap();
    drop(command);
    let deadline = Instant::now() + Duration::from_secs(5);
    while !ready.exists() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(10));
    }
    drop(master);
    let output = child.wait_with_output().unwrap();
    let (size, window) = probe_result(dir.path(), &output);
    assert_eq!(size, window);
    assert_eq!(window, format!("Some({})", libc::EIO));
}

/// Re-runs this binary as `probe_size`, with a `tput` on `PATH` that leaves a marker.
fn probe_command(dir: &Path) -> Command {
    let tput = dir.join("tput");
    std::fs::write(&tput, "#!/bin/sh\n: >\"$VIBE_TEST_TPUT_MARKER\"\necho 80\n").unwrap();
    std::fs::set_permissions(&tput, std::fs::Permissions::from_mode(0o700)).unwrap();
    let mut command = Command::new(std::env::current_exe().unwrap());
    command
        .args(["--ignored", "--exact", "--nocapture"])
        .arg(test_name!("probe_size"))
        .env("PATH", dir)
        .env(MARKER_ENV, dir.join("tput-ran"))
        .env(RESULT_ENV, dir.join("result"))
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    command
}

/// The `size()` and `window_size()` errnos the probe saw, once no `tput` ran.
fn probe_result(dir: &Path, output: &Output) -> (String, String) {
    assert!(!dir.join("tput-ran").exists(), "size() ran tput");
    let result = std::fs::read_to_string(dir.join("result"))
        .unwrap_or_else(|error| panic!("the probe wrote no result ({error}): {output:?}"));
    let (size, window) = result.split_once(' ').unwrap();
    (size.to_owned(), window.to_owned())
}

/// Writes its result to a file: on a hung-up terminal, libtest cannot print it.
#[test]
#[ignore]
fn probe_size() {
    if let Some(ready) = std::env::var_os(READY_ENV) {
        // Like the TUI, read the size with stdout on the terminal.
        assert_eq!(unsafe { libc::dup2(0, 1) }, 1);
        std::fs::write(ready, "").unwrap();
    }
    let deadline = Instant::now() + Duration::from_secs(5);
    while crossterm::terminal::window_size().is_ok() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(10));
    }
    let size = crossterm::terminal::size().err().map(|e| e.raw_os_error());
    let window = crossterm::terminal::window_size()
        .err()
        .map(|e| e.raw_os_error());
    let errno = |error: Option<Option<i32>>| match error {
        Some(Some(code)) => format!("Some({code})"),
        other => format!("{other:?}"),
    };
    let result = format!("{} {}", errno(size), errno(window));
    std::fs::write(std::env::var(RESULT_ENV).unwrap(), result).unwrap();
}
