//! `--setup` must leave the alternate screen (`\x1b[?1049l`) at most once,
//! strictly before printing its exit confirmation or cancellation line, so
//! terminals like iTerm2 and xterm.js never restore the cursor over it.

#![cfg(unix)]

use std::fs::File;
use std::io::{Read, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::json;

use crate::common::self_exec::self_launch;
use crate::onboarding_common::fake_server;
use crate::onboarding_common::status::default_status;

pub(super) const LEAVE_ALT_SCREEN: &[u8] = b"\x1b[?1049l";

#[test]
#[ignore]
fn fake_setup_server_clean() {
    serve_setup(None);
}

#[test]
#[ignore]
fn fake_setup_server_shell_override() {
    serve_setup(Some("process_env"));
}

#[test]
#[ignore]
fn fake_setup_server_shell_exports_the_saved_key() {
    serve_setup_with(
        Some("process_env"),
        json!({"outcome": "completed", "sameAsProcessEnv": true}),
    );
}

fn serve_setup(active_source: Option<&'static str>) {
    serve_setup_with(active_source, json!({"outcome": "completed"}));
}

fn serve_setup_with(active_source: Option<&'static str>, stored: serde_json::Value) {
    fake_server::serve_scripted(move |method, _msg| match method {
        "initialize" => Ok(json!({"serverInfo": {"version": "test"}})),
        "setup/status" => {
            let mut status = default_status();
            status.active_credential_source = active_source.map(str::to_owned);
            Ok(serde_json::to_value(status).unwrap())
        }
        "setup/store-credential" => Ok(stored.clone()),
        "setup/submit-choices" => Ok(json!({"outcome": "completed", "failures": []})),
        _ => Ok(json!({})),
    });
}

pub(super) struct PtySetup {
    child: Child,
    master: File,
    _home: tempfile::TempDir,
    output: Vec<u8>,
}

impl PtySetup {
    pub(super) fn spawn(server_test: &str) -> Self {
        Self::spawn_with_args(server_test, &["--setup"])
    }

    pub(super) fn spawn_with_args(server_test: &str, args: &[&str]) -> Self {
        let home = tempfile::tempdir().unwrap();
        let launch = self_launch(server_test);
        let mut cmd_parts = vec![launch.program];
        cmd_parts.extend(launch.args);
        let app_server_cmd = shlex::try_join(cmd_parts.iter().map(String::as_str)).unwrap();

        let mut master = -1;
        let mut slave = -1;
        let mut size = libc::winsize {
            ws_row: 30,
            ws_col: 100,
            ws_xpixel: 0,
            ws_ypixel: 0,
        };
        assert_eq!(
            unsafe {
                libc::openpty(
                    &mut master,
                    &mut slave,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    &raw mut size,
                )
            },
            0
        );
        let (master, slave) = unsafe { (File::from_raw_fd(master), File::from_raw_fd(slave)) };
        assert_eq!(
            unsafe { libc::fcntl(master.as_raw_fd(), libc::F_SETFD, libc::FD_CLOEXEC) },
            0
        );
        assert_eq!(
            unsafe { libc::fcntl(master.as_raw_fd(), libc::F_SETFL, libc::O_NONBLOCK) },
            0
        );

        let mut command = Command::new(env!("CARGO_BIN_EXE_vibe-rs"));
        command
            .args(args)
            .current_dir(home.path())
            .env("VIBE_HOME", home.path())
            .env("VIBE_APP_SERVER_CMD", app_server_cmd)
            .env("VIBE_TEST_DISABLE_KEYRING", "1")
            .env("TERM", "xterm-256color")
            .env("NO_COLOR", "1")
            .env_remove("MISTRAL_API_KEY")
            .env_remove("VIBE_ACTIVE_MODEL")
            .env_remove("VIBE_CLI_OIDC_ENABLED")
            .env_remove("VIBE_APP_SERVER_BIN")
            .env_remove("VIBE_APP_SERVER_CWD")
            .env_remove("VIBE_REPLAY_FIXTURE")
            .env_remove("VIBE_REPLAY_BIN")
            .env_remove("SENTRY_DSN")
            .stdin(Stdio::from(slave.try_clone().unwrap()))
            .stdout(Stdio::from(slave.try_clone().unwrap()))
            .stderr(Stdio::from(slave));
        unsafe {
            command.pre_exec(|| {
                if libc::setsid() == -1 || libc::ioctl(0, libc::TIOCSCTTY as _, 0) == -1 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let child = command.spawn().unwrap();
        Self {
            child,
            master,
            _home: home,
            output: Vec::new(),
        }
    }

    fn drain(&mut self) {
        let mut buf = [0u8; 4096];
        loop {
            match self.master.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => self.output.extend_from_slice(&buf[..n]),
                Err(err) if err.kind() == std::io::ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
    }

    pub(super) fn wait_for(&mut self, needle: &[u8]) {
        let deadline = Instant::now() + Duration::from_secs(10);
        while !self.output.windows(needle.len()).any(|w| w == needle) {
            self.drain();
            assert!(
                Instant::now() < deadline,
                "timed out waiting for {:?}; output tail: {:?}",
                String::from_utf8_lossy(needle),
                String::from_utf8_lossy(&self.output[self.output.len().saturating_sub(512)..])
            );
            thread::sleep(Duration::from_millis(10));
        }
    }

    pub(super) fn send(&mut self, bytes: &[u8]) {
        self.master.write_all(bytes).unwrap();
        self.master.flush().unwrap();
    }

    pub(super) fn wait_exit(mut self) -> (std::process::ExitStatus, Vec<u8>) {
        let deadline = Instant::now() + Duration::from_secs(10);
        let status = loop {
            self.drain();
            if let Some(status) = self.child.try_wait().unwrap() {
                break status;
            }
            assert!(Instant::now() < deadline, "vibe-rs --setup did not exit");
            thread::sleep(Duration::from_millis(10));
        };
        // Drain any remaining bytes buffered in the PTY kernel queue.
        let settle = Instant::now() + Duration::from_millis(100);
        while Instant::now() < settle {
            let before = self.output.len();
            self.drain();
            if self.output.len() == before {
                thread::sleep(Duration::from_millis(10));
            }
        }
        (status, std::mem::take(&mut self.output))
    }
}

impl Drop for PtySetup {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

pub(super) fn find_all(haystack: &[u8], needle: &[u8]) -> Vec<usize> {
    haystack
        .windows(needle.len())
        .enumerate()
        .filter_map(|(i, w)| (w == needle).then_some(i))
        .collect()
}

#[test]
fn setup_complete_emits_leave_alternate_screen_once_before_confirmation_and_override_warning() {
    let mut pty = PtySetup::spawn(&test_name!("fake_setup_server_shell_override"));
    pty.wait_for(b"continue");
    pty.send(b"\r");
    pty.wait_for(b"theme");
    pty.send(b"\r");
    pty.wait_for(b"Use an API key");
    pty.send(b"\x1b[B\r");
    pty.wait_for(b"Paste API key");
    pty.send(b"test-api-key-123\r");

    let (status, raw) = pty.wait_exit();
    assert!(status.success(), "expected exit 0, got {status:?}");

    let leaves = find_all(&raw, LEAVE_ALT_SCREEN);
    assert_eq!(
        leaves.len(),
        1,
        "expected exactly one LeaveAlternateScreen (\\x1b[?1049l), got {} at {leaves:?}",
        leaves.len()
    );
    let after_leave = String::from_utf8_lossy(&raw[leaves[0] + LEAVE_ALT_SCREEN.len()..]);
    assert!(
        after_leave.contains("Setup complete"),
        "confirmation missing after LeaveAlternateScreen: {after_leave:?}"
    );
    assert!(
        after_leave.contains("Saved Mistral API key (MISTRAL_API_KEY)."),
        "saved-credential confirmation missing: {after_leave:?}"
    );
    assert!(
        after_leave.contains(
            "Warning: MISTRAL_API_KEY is set in your shell environment and overrides your saved API key."
        ),
        "repeated shell-override warning missing: {after_leave:?}"
    );
}

#[test]
fn setup_complete_skips_the_override_warning_when_the_shell_exports_the_saved_key() {
    let mut pty = PtySetup::spawn(&test_name!("fake_setup_server_shell_exports_the_saved_key"));
    pty.wait_for(b"continue");
    pty.send(b"\r");
    pty.wait_for(b"theme");
    pty.send(b"\r");
    pty.wait_for(b"Use an API key");
    pty.send(b"\x1b[B\r");
    pty.wait_for(b"Paste API key");
    pty.send(b"test-api-key-123\r");

    let (status, raw) = pty.wait_exit();
    assert!(status.success(), "expected exit 0, got {status:?}");

    let leaves = find_all(&raw, LEAVE_ALT_SCREEN);
    let after_leave = String::from_utf8_lossy(&raw[leaves[0] + LEAVE_ALT_SCREEN.len()..]);
    assert!(
        after_leave.contains("Saved Mistral API key (MISTRAL_API_KEY)."),
        "saved-credential confirmation missing: {after_leave:?}"
    );
    assert!(
        !after_leave.contains("is set in your shell environment"),
        "the shell exports the saved key, so no override warning: {after_leave:?}"
    );
}

#[test]
fn setup_cancel_emits_leave_alternate_screen_once_before_cancel_message() {
    let mut pty = PtySetup::spawn(&test_name!("fake_setup_server_clean"));
    pty.wait_for(b"Welcome");
    pty.send(b"\x03");

    let (status, raw) = pty.wait_exit();
    assert!(
        status.success(),
        "expected exit 0 on cancel, got {status:?}"
    );

    let leaves = find_all(&raw, LEAVE_ALT_SCREEN);
    assert_eq!(
        leaves.len(),
        1,
        "expected exactly one LeaveAlternateScreen (\\x1b[?1049l) on cancel, got {} at {leaves:?}",
        leaves.len()
    );
    let after_leave = String::from_utf8_lossy(&raw[leaves[0] + LEAVE_ALT_SCREEN.len()..]);
    assert!(
        after_leave.contains("Setup cancelled. See you next time!"),
        "cancel message missing after LeaveAlternateScreen: {after_leave:?}"
    );
}
