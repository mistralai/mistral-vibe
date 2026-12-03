//! One-shot terminal queries on the tty, before the TUI reads input.

use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, RawFd};
use std::time::Duration;

const TIMEOUT: Duration = Duration::from_millis(500);
/// A reply later than this reaches the shell; only a terminal that never answers waits it out.
const EXIT_TIMEOUT: Duration = Duration::from_secs(2);
const MAX_RESPONSE_BYTES: usize = 512;

/// Multiplexers may not forward terminal queries or their replies; a `TMUX` a terminal inherited from a pane is no multiplexer.
pub fn in_multiplexer() -> bool {
    use crate::terminal_detect::{in_tmux, multiplexer, Env};
    in_tmux(&Env) || matches!(multiplexer(&Env), Some("screen" | "zellij"))
}

pub fn open() -> Option<File> {
    OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/tty")
        .ok()
}

/// Send `query` and read the reply until `complete`; `None` when input is already pending.
pub fn query(tty: &mut File, query: &[u8], complete: fn(&[u8]) -> bool) -> Option<Vec<u8>> {
    let fd = tty.as_raw_fd();
    let _guard = TermiosGuard::raw(fd)?;
    if readable(fd, Duration::ZERO).ok()? {
        return None;
    }
    tty.write_all(query).ok()?;
    tty.flush().ok()?;
    read_until(tty, complete, TIMEOUT, false).ok()
}

/// Discard input up to the reply to `barrier`, when given, then flush what is left.
pub fn drain(tty: &mut File, barrier: Option<&[u8]>, complete: fn(&[u8]) -> bool) {
    if let Some(barrier) = barrier {
        if tty.write_all(barrier).and_then(|()| tty.flush()).is_ok() {
            let _ = read_until(tty, complete, EXIT_TIMEOUT, true);
        }
    }
    unsafe { libc::tcflush(tty.as_raw_fd(), libc::TCIFLUSH) };
}

struct TermiosGuard {
    fd: RawFd,
    original: libc::termios,
}

impl TermiosGuard {
    fn raw(fd: RawFd) -> Option<Self> {
        let mut original = unsafe { std::mem::zeroed() };
        if unsafe { libc::tcgetattr(fd, &mut original) } != 0 {
            return None;
        }
        let mut raw = original;
        unsafe { libc::cfmakeraw(&mut raw) };
        if unsafe { libc::tcsetattr(fd, libc::TCSANOW, &raw) } != 0 {
            return None;
        }
        Some(Self { fd, original })
    }
}

impl Drop for TermiosGuard {
    fn drop(&mut self) {
        unsafe { libc::tcsetattr(self.fd, libc::TCSADRAIN, &self.original) };
    }
}

/// Read until `complete` matches the kept bytes: the whole reply, or with `tail` only those since the last escape.
fn read_until(
    tty: &mut File,
    complete: fn(&[u8]) -> bool,
    timeout: Duration,
    tail: bool,
) -> io::Result<Vec<u8>> {
    let deadline = crate::clock::real_now() + timeout;
    let mut kept = Vec::new();
    while (tail || kept.len() < MAX_RESPONSE_BYTES) && !complete(&kept) {
        let remaining = deadline.saturating_duration_since(crate::clock::real_now());
        if remaining.is_zero() || !readable(tty.as_raw_fd(), remaining)? {
            break;
        }
        let mut byte = [0];
        if tty.read(&mut byte)? == 0 {
            break;
        }
        if tail && byte[0] == 0x1b {
            kept.clear();
        }
        if kept.len() < MAX_RESPONSE_BYTES {
            kept.push(byte[0]);
        }
    }
    Ok(kept)
}

fn readable(fd: RawFd, timeout: Duration) -> io::Result<bool> {
    let deadline = crate::clock::real_now() + timeout;
    loop {
        let remaining = deadline.saturating_duration_since(crate::clock::real_now());
        let mut read_fds = unsafe { std::mem::zeroed() };
        unsafe {
            libc::FD_ZERO(&mut read_fds);
            libc::FD_SET(fd, &mut read_fds);
        }
        let mut timeval = libc::timeval {
            tv_sec: remaining.as_secs() as libc::time_t,
            tv_usec: remaining.subsec_micros() as libc::suseconds_t,
        };
        let result = unsafe {
            libc::select(
                fd + 1,
                &mut read_fds,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &mut timeval,
            )
        };
        if result >= 0 {
            return Ok(result > 0 && unsafe { libc::FD_ISSET(fd, &read_fds) });
        }
        let error = io::Error::last_os_error();
        if error.kind() != io::ErrorKind::Interrupted || remaining.is_zero() {
            return Err(error);
        }
    }
}
