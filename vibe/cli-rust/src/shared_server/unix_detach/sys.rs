//! Low-level POSIX pipe, wait, and errno helpers for `unix_detach`.

use std::io;
use std::os::fd::{FromRawFd, OwnedFd, RawFd};
use std::time::Duration;

use crate::clock;

pub(super) enum Reap {
    Running,
    Exited(libc::c_int),
    Gone,
}

pub(super) fn open_devnull() -> io::Result<OwnedFd> {
    let fd = unsafe { libc::open(c"/dev/null".as_ptr(), libc::O_RDWR | libc::O_CLOEXEC) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

pub(super) fn create_pipe(nonblock: bool) -> io::Result<(OwnedFd, OwnedFd)> {
    let (r, w) = unsafe { create_pipe_raw(nonblock) }.map_err(io::Error::from_raw_os_error)?;
    Ok(unsafe { (OwnedFd::from_raw_fd(r), OwnedFd::from_raw_fd(w)) })
}

pub(super) unsafe fn create_pipe_raw(nonblock: bool) -> Result<(RawFd, RawFd), libc::c_int> {
    let mut fds = [-1 as RawFd; 2];
    #[cfg(target_os = "linux")]
    {
        let flags = libc::O_CLOEXEC | if nonblock { libc::O_NONBLOCK } else { 0 };
        if libc::pipe2(fds.as_mut_ptr(), flags) != 0 {
            return Err(last_errno());
        }
        Ok((fds[0], fds[1]))
    }
    #[cfg(not(target_os = "linux"))]
    {
        if libc::pipe(fds.as_mut_ptr()) != 0 {
            return Err(last_errno());
        }
        let ok = fds
            .iter()
            .all(|&fd| libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) == 0)
            && (!nonblock || fds.iter().all(|&fd| set_nonblock_raw(fd).is_ok()));
        if !ok {
            let err = last_errno();
            libc::close(fds[0]);
            libc::close(fds[1]);
            return Err(err);
        }
        Ok((fds[0], fds[1]))
    }
}

unsafe fn set_nonblock_raw(fd: RawFd) -> Result<(), libc::c_int> {
    let flags = libc::fcntl(fd, libc::F_GETFL);
    if flags < 0 || libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) != 0 {
        return Err(last_errno());
    }
    Ok(())
}

pub(super) fn set_nonblock(fd: RawFd) -> io::Result<()> {
    unsafe { set_nonblock_raw(fd) }.map_err(io::Error::from_raw_os_error)
}

pub(super) unsafe fn try_reap(pid: libc::pid_t) -> Reap {
    loop {
        let mut raw_status: libc::c_int = 0;
        let rc = libc::waitpid(pid, &mut raw_status, libc::WNOHANG);
        if rc == pid {
            return Reap::Exited(raw_status);
        }
        if rc == 0 {
            return Reap::Running;
        }
        if last_errno() != libc::EINTR {
            return Reap::Gone;
        }
    }
}

pub(super) fn reap_blocking(pid: libc::pid_t) {
    let mut raw_status: libc::c_int = 0;
    loop {
        let rc = unsafe { libc::waitpid(pid, &mut raw_status, 0) };
        if rc >= 0 || last_errno() != libc::EINTR {
            return;
        }
    }
}

pub(super) unsafe fn dup2_retry(src: RawFd, dst: RawFd) -> libc::c_int {
    loop {
        let rc = libc::dup2(src, dst);
        if rc >= 0 || last_errno() != libc::EINTR {
            return rc;
        }
    }
}

pub(super) unsafe fn write_start(fd: RawFd, tag: u8, payload: [u8; 4]) {
    let msg = [tag, payload[0], payload[1], payload[2], payload[3]];
    write_all_raw(fd, &msg);
}

pub(super) unsafe fn write_all_raw(fd: RawFd, data: &[u8]) {
    let mut offset = 0usize;
    while offset < data.len() {
        let remaining = data.len() - offset;
        let written = libc::write(fd, data.as_ptr().add(offset).cast(), remaining);
        if written > 0 {
            offset += (written as usize).min(remaining);
        } else if written < 0 && last_errno() == libc::EINTR {
            continue;
        } else {
            return;
        }
    }
}

pub(super) unsafe fn read_exact_nosig(fd: RawFd, buf: &mut [u8]) -> usize {
    let mut offset = 0usize;
    while offset < buf.len() {
        let remaining = buf.len() - offset;
        let n = libc::read(fd, buf.as_mut_ptr().add(offset).cast(), remaining);
        if n == 0 {
            break;
        }
        if n < 0 {
            if last_errno() == libc::EINTR {
                continue;
            }
            break;
        }
        offset += (n as usize).min(remaining);
    }
    offset
}

pub(super) fn read_exact_timeout(
    fd: RawFd,
    buf: &mut [u8],
    timeout: Duration,
) -> io::Result<usize> {
    let deadline = clock::real_now() + timeout;
    let mut offset = 0usize;
    while offset < buf.len() {
        let remaining = deadline.saturating_duration_since(clock::real_now());
        if remaining.is_zero() {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "timed out waiting for detached server monitor",
            ));
        }
        let timeout_ms = (remaining.as_millis().min(i32::MAX as u128) as libc::c_int).max(1);
        let mut pfd = libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        };
        let ready = unsafe { libc::poll(&mut pfd, 1, timeout_ms) };
        if ready == 0 {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "timed out waiting for detached server monitor",
            ));
        }
        if ready < 0 {
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(err);
        }
        let left = buf.len() - offset;
        let n = unsafe { libc::read(fd, buf.as_mut_ptr().add(offset).cast(), left) };
        if n == 0 {
            break;
        }
        if n < 0 {
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(err);
        }
        offset += (n as usize).min(left);
    }
    Ok(offset)
}

pub(super) fn drain_until_eof(fd: RawFd, timeout: Duration) {
    let deadline = clock::real_now() + timeout;
    let mut buf = [0u8; 64];
    loop {
        let remaining = deadline.saturating_duration_since(clock::real_now());
        if remaining.is_zero() {
            return;
        }
        let timeout_ms = (remaining.as_millis().min(i32::MAX as u128) as libc::c_int).max(1);
        let mut pfd = libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        };
        let ready = unsafe { libc::poll(&mut pfd, 1, timeout_ms) };
        if ready <= 0 {
            if ready < 0 && last_errno() == libc::EINTR {
                continue;
            }
            return;
        }
        let n = unsafe { libc::read(fd, buf.as_mut_ptr().cast(), buf.len()) };
        if n == 0 {
            return;
        }
        if n < 0 && last_errno() != libc::EINTR {
            return;
        }
    }
}

#[cfg(any(
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "dragonfly"
))]
pub(super) fn last_errno() -> libc::c_int {
    unsafe { *libc::__error() }
}

#[cfg(any(
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "dragonfly"
))]
pub(super) fn set_errno(val: libc::c_int) {
    unsafe {
        *libc::__error() = val;
    }
}

#[cfg(any(target_os = "netbsd", target_os = "openbsd"))]
pub(super) fn last_errno() -> libc::c_int {
    unsafe { *libc::__errno() }
}

#[cfg(any(target_os = "netbsd", target_os = "openbsd"))]
pub(super) fn set_errno(val: libc::c_int) {
    unsafe {
        *libc::__errno() = val;
    }
}

#[cfg(target_os = "linux")]
pub(super) fn last_errno() -> libc::c_int {
    unsafe { *libc::__errno_location() }
}

#[cfg(target_os = "linux")]
pub(super) fn set_errno(val: libc::c_int) {
    unsafe {
        *libc::__errno_location() = val;
    }
}

#[cfg(not(any(
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "dragonfly",
    target_os = "netbsd",
    target_os = "openbsd",
    target_os = "linux"
)))]
pub(super) fn last_errno() -> libc::c_int {
    io::Error::last_os_error().raw_os_error().unwrap_or(0)
}

#[cfg(not(any(
    target_os = "macos",
    target_os = "ios",
    target_os = "freebsd",
    target_os = "dragonfly",
    target_os = "netbsd",
    target_os = "openbsd",
    target_os = "linux"
)))]
pub(super) fn set_errno(_: libc::c_int) {}
