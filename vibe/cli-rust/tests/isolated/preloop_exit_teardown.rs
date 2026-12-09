//! Keyless first-launch Ctrl+C restores the terminal immediately before
//! waiting on boot cancel grace or child reap, emitting `\x1b[?1049l` once.

#![cfg(unix)]

use std::thread;
use std::time::{Duration, Instant};

use serde_json::json;

use crate::onboarding_common::fake_server;
use crate::onboarding_common::status::default_status;
use crate::setup_exit_teardown::{find_all, PtySetup, LEAVE_ALT_SCREEN};

#[test]
#[ignore]
fn fake_preloop_server_stalling_initialize() {
    fake_server::serve_scripted(|method, _msg| {
        if method == "initialize" {
            thread::sleep(Duration::from_secs(10));
        }
        Ok(json!({"serverInfo": {"version": "test"}}))
    });
}

#[test]
#[ignore]
fn fake_preloop_server_stalling_shutdown() {
    fake_server::serve_scripted(|method, _msg| match method {
        "initialize" => Ok(json!({"serverInfo": {"version": "test"}})),
        "setup/status" => Ok(serde_json::to_value(default_status()).unwrap()),
        _ => Ok(json!({})),
    });
    // Hold open after stdin EOF so `reap_round_child` hits its grace period.
    thread::sleep(Duration::from_secs(10));
}

#[test]
fn keyless_welcome_cancel_restores_before_boot_grace_and_leaves_alt_screen_once() {
    let mut pty =
        PtySetup::spawn_with_args(&test_name!("fake_preloop_server_stalling_initialize"), &[]);
    pty.wait_for(b"Welcome");
    let sent_at = Instant::now();
    pty.send(b"\x03");
    pty.wait_for(LEAVE_ALT_SCREEN);
    let restore_elapsed = sent_at.elapsed();
    assert!(
        restore_elapsed < Duration::from_millis(500),
        "expected terminal restore well below 1s boot cancel grace, took {restore_elapsed:?}"
    );

    let (status, raw) = pty.wait_exit();
    assert!(
        status.success(),
        "expected exit 0 on cancel, got {status:?}"
    );
    let leaves = find_all(&raw, LEAVE_ALT_SCREEN);
    assert_eq!(
        leaves.len(),
        1,
        "expected exactly one LeaveAlternateScreen (\\x1b[?1049l), got {} at {leaves:?}",
        leaves.len()
    );
    let after_leave = String::from_utf8_lossy(&raw[leaves[0] + LEAVE_ALT_SCREEN.len()..]);
    assert!(
        after_leave.contains("Setup cancelled. See you next time!"),
        "cancel message missing after LeaveAlternateScreen: {after_leave:?}"
    );
}

#[test]
fn keyless_missing_cancel_restores_before_reap_grace_and_leaves_alt_screen_once() {
    let mut pty =
        PtySetup::spawn_with_args(&test_name!("fake_preloop_server_stalling_shutdown"), &[]);
    pty.wait_for(b"continue");
    pty.send(b"\r");
    pty.wait_for(b"theme");
    let sent_at = Instant::now();
    pty.send(b"\x03");
    pty.wait_for(LEAVE_ALT_SCREEN);
    let restore_elapsed = sent_at.elapsed();
    assert!(
        restore_elapsed < Duration::from_millis(500),
        "expected terminal restore well below 2s shutdown grace, took {restore_elapsed:?}"
    );

    let (status, raw) = pty.wait_exit();
    assert!(
        status.success(),
        "expected exit 0 on cancel, got {status:?}"
    );
    let leaves = find_all(&raw, LEAVE_ALT_SCREEN);
    assert_eq!(
        leaves.len(),
        1,
        "expected exactly one LeaveAlternateScreen (\\x1b[?1049l), got {} at {leaves:?}",
        leaves.len()
    );
    let after_leave = String::from_utf8_lossy(&raw[leaves[0] + LEAVE_ALT_SCREEN.len()..]);
    assert!(
        after_leave.contains("Setup cancelled. See you next time!"),
        "cancel message missing after LeaveAlternateScreen: {after_leave:?}"
    );
}
