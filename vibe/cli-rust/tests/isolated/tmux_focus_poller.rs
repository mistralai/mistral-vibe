//! The tmux focus poller sends focus changes but never keeps the terminal's event channel open on its own.
#![cfg(unix)]

use std::os::unix::fs::PermissionsExt;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;
use std::time::Duration;

use crossterm::event::Event;
use tokio::sync::mpsc;
use vibe_rs::tmux::focus;

#[test]
fn the_channel_closes_once_the_terminal_reader_drops_its_sender() {
    let dir = tempfile::tempdir().expect("fake tmux dir");
    let script = dir.path().join("tmux");
    std::fs::write(&script, "#!/bin/sh\nprintf '0\\t0\\t1\\t1\\n'\n").expect("write fake tmux");
    std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755))
        .expect("make fake tmux executable");
    // macOS scans a new executable on its first run, which can exceed the probe timeout under load.
    let _ = std::process::Command::new(&script).output();
    std::env::set_var("PATH", dir.path());
    std::env::set_var("TMUX", "/tmp/tmux-test/default,1,0");
    std::env::set_var("TMUX_PANE", "%3");
    std::env::set_var("TERM_PROGRAM", "tmux");

    let (tx, mut rx) = mpsc::channel(8);
    focus::spawn(tx.downgrade(), Arc::new(AtomicBool::new(false)));
    assert_eq!(rx.blocking_recv(), Some(Event::FocusLost));

    drop(tx);
    let (done_tx, done) = std::sync::mpsc::channel();
    std::thread::spawn(move || done_tx.send(rx.blocking_recv()));
    let end = done.recv_timeout(Duration::from_secs(5));
    assert_eq!(end, Ok(None), "the poller kept the channel open");
}
