//! End-to-end PTY and environment isolation tests for OSC 7577 Program Resume.

#![cfg(unix)]

use std::fs::File;
use std::io::{Read, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use base64::{engine::general_purpose::STANDARD, Engine};
use vibe_rs::program_resume::compute_mac;

const TEST_TOKEN: &str = "dummy-token-replace-me";

struct PtyRun {
    child: Child,
    master: Option<File>,
    home: tempfile::TempDir,
    output: Vec<u8>,
}

impl PtyRun {
    fn start(token: Option<&str>) -> Self {
        let home = tempfile::tempdir().unwrap();
        let backend = home.path().join("backend");
        let fixture = home.path().join("fixture.json");
        let base_fixture_path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../client-e2e/fixtures/fixture.json");
        let mut fixture_json: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string(&base_fixture_path).expect("read base fixture"),
        )
        .expect("parse base fixture");
        fixture_json["handshake"]["session/start"]["state"]["session"]["id"] =
            serde_json::json!("sess-osc7577-test");
        fixture_json["handshake"]["session/start"]["state"]["session"]["cwd"] =
            serde_json::json!(home.path().to_string_lossy());
        fixture_json["handshake"]["runtime/read"]["sessionLog"] = serde_json::json!({
            "enabled": true,
            "sessionId": "sess-osc7577-test",
            "persisted": true,
            "path": "/tmp/sess.json",
            "title": null,
            "needsInitialAutoTitle": false
        });
        fixture_json["handshake"]["session/log/read"] = serde_json::json!({
            "log": {
                "enabled": true,
                "persisted": true,
                "sessionId": "sess-osc7577-test"
            }
        });
        std::fs::write(&fixture, fixture_json.to_string()).unwrap();
        // Minimal JSON-RPC backend that logs OSC7577_TOKEN presence to a file and answers startup RPCs.
        std::fs::write(
            &backend,
            r#"#!/bin/sh
if [ -n "${OSC7577_TOKEN+x}" ]; then
  printf 'LEAKED:%s\n' "$OSC7577_TOKEN" > "$VIBE_HOME/child_token.txt"
else
  printf 'CLEAN\n' > "$VIBE_HOME/child_token.txt"
fi
exec python3 -u -c '
import json, sys
fixture = json.load(open(sys.argv[1]))["handshake"]
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg.get("method", "")
    result = fixture.get(method, {})
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n")
    sys.stdout.flush()
' "$VIBE_HOME/fixture.json"
"#,
        )
        .unwrap();
        std::fs::set_permissions(&backend, std::fs::Permissions::from_mode(0o700)).unwrap();

        let mut master = -1;
        let mut slave = -1;
        let mut size = libc::winsize {
            ws_row: 24,
            ws_col: 80,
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
            .current_dir(home.path())
            .env("VIBE_HOME", home.path())
            .env("VIBE_APP_SERVER_BIN", &backend)
            .env("VIBE_INVOCATION_BIN", "vibe")
            .env("MISTRAL_API_KEY", "osc7577-test-key")
            .env("VIBE_TEST_DISABLE_KEYRING", "1")
            .env("TERM", "xterm-256color")
            .env_remove("VIBE_APP_SERVER_CMD")
            .env_remove("VIBE_APP_SERVER_CWD")
            .env_remove("VIBE_REPLAY_FIXTURE")
            .env_remove("VIBE_REPLAY_BIN")
            .env_remove("SENTRY_DSN")
            .stdin(Stdio::from(slave.try_clone().unwrap()))
            .stdout(Stdio::from(slave.try_clone().unwrap()))
            .stderr(Stdio::from(slave));
        match token {
            Some(tok) => {
                command.env("OSC7577_TOKEN", tok);
            }
            None => {
                command.env_remove("OSC7577_TOKEN");
            }
        }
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
            master: Some(master),
            home,
            output: Vec::new(),
        }
    }

    fn drain(&mut self) {
        let Some(master) = self.master.as_mut() else {
            return;
        };
        let mut buf = [0u8; 8192];
        while let Ok(size) = master.read(&mut buf) {
            if size == 0 {
                break;
            }
            self.output.extend_from_slice(&buf[..size]);
        }
    }

    fn wait_for_report(&mut self) -> Vec<String> {
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            self.drain();
            let reports = extract_osc7577(&self.output);
            if !reports.is_empty() {
                return reports;
            }
            assert!(
                Instant::now() < deadline,
                "timed out waiting for OSC 7577 report; output={:?}; child_token={:?}",
                String::from_utf8_lossy(&self.output),
                std::fs::read_to_string(self.home.path().join("child_token.txt")).ok()
            );
            assert!(
                self.child.try_wait().unwrap().is_none(),
                "CLI exited before reporting"
            );
            thread::sleep(Duration::from_millis(15));
        }
    }

    fn wait_exit(&mut self) {
        let deadline = Instant::now() + Duration::from_secs(10);
        while self.child.try_wait().unwrap().is_none() {
            self.drain();
            assert!(Instant::now() < deadline, "CLI did not exit in time");
            thread::sleep(Duration::from_millis(15));
        }
        self.drain();
    }
    fn assert_no_clear_on_signal(sig: libc::c_int) {
        let mut run = PtyRun::start(Some(TEST_TOKEN));
        let initial = run.wait_for_report();
        verify_mac(&initial[0], TEST_TOKEN);
        unsafe {
            libc::kill(run.child.id() as libc::pid_t, sig);
        }
        run.wait_exit();
        let all = extract_osc7577(&run.output);
        assert!(
            !all.iter().any(|body| body.contains(":clear=1:")),
            "signal {sig} must NOT emit clear=1, got: {all:?}"
        );
    }
}

impl Drop for PtyRun {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn extract_osc7577(bytes: &[u8]) -> Vec<String> {
    let prefix = b"\x1b]7577;";
    let st = b"\x1b\\";
    let mut out = Vec::new();
    let mut i = 0;
    while let Some(pos) = bytes[i..].windows(prefix.len()).position(|w| w == prefix) {
        let start = i + pos + prefix.len();
        let Some(end_rel) = bytes[start..].windows(st.len()).position(|w| w == st) else {
            break;
        };
        let body = String::from_utf8(bytes[start..start + end_rel].to_vec()).expect("utf8 body");
        out.push(body);
        i = start + end_rel + st.len();
    }
    out
}

fn verify_mac(body: &str, token: &str) {
    let (before_mac, mac) = body.rsplit_once(":mac=").expect("body must end with :mac=");
    assert_eq!(mac, compute_mac(before_mac, token), "MAC mismatch: {body}");
}

#[test]
fn strips_token_from_app_server_reports_resume_and_clears_on_user_exit() {
    let mut run = PtyRun::start(Some(TEST_TOKEN));
    let initial = run.wait_for_report();
    verify_mac(&initial[0], TEST_TOKEN);
    let expected_argv = format!(
        "argv={},{},{}",
        STANDARD.encode("vibe"),
        STANDARD.encode("--resume"),
        STANDARD.encode("sess-osc7577-test")
    );
    assert!(
        initial[0].contains(&expected_argv),
        "unexpected report body: {}",
        initial[0]
    );
    assert!(
        !String::from_utf8_lossy(&run.output).contains(TEST_TOKEN),
        "token must never appear on stdout"
    );

    let child_token = std::fs::read_to_string(run.home.path().join("child_token.txt")).unwrap();
    assert_eq!(child_token.trim(), "CLEAN");

    // User-initiated exit via /exit must emit clear=1.
    run.master.as_mut().unwrap().write_all(b"/exit\r").unwrap();
    run.wait_exit();

    let all = extract_osc7577(&run.output);
    assert!(
        all.len() >= 2,
        "expected report and shutdown clear, got: {all:?}"
    );
    let last = all.last().unwrap();
    verify_mac(last, TEST_TOKEN);
    assert!(
        last.contains(":clear=1:mac="),
        "expected clear=1 on user exit, got: {last}"
    );
}

#[test]
fn does_not_clear_on_sigterm() {
    PtyRun::assert_no_clear_on_signal(libc::SIGTERM);
}

#[test]
fn does_not_clear_on_sighup() {
    PtyRun::assert_no_clear_on_signal(libc::SIGHUP);
}
