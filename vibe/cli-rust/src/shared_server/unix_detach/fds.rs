//! File descriptor isolation for the detached POSIX monitor process.

use std::os::fd::RawFd;

#[cfg(not(target_os = "macos"))]
use super::sys::dup2_retry;
use super::sys::last_errno;

pub(super) const MONITOR_FD_COUNT: usize = 4;
const STDIO_END: RawFd = 3;
#[cfg(not(target_os = "macos"))]
const MONITOR_FD_END: RawFd = STDIO_END + MONITOR_FD_COUNT as RawFd;

#[cfg(target_os = "macos")]
pub(super) unsafe fn prepare_monitor_fds(
    fds: &mut [RawFd; MONITOR_FD_COUNT],
) -> Result<(), libc::c_int> {
    move_fds_above_stdio(fds)?;
    close_unlisted_macos(fds);
    Ok(())
}

#[cfg(not(target_os = "macos"))]
pub(super) unsafe fn prepare_monitor_fds(
    fds: &mut [RawFd; MONITOR_FD_COUNT],
) -> Result<(), libc::c_int> {
    compact_monitor_fds(fds)?;
    for fd in 0..STDIO_END {
        libc::close(fd);
    }
    close_fds_from(MONITOR_FD_END);
    Ok(())
}

pub(super) unsafe fn move_fds_above_stdio(fds: &mut [RawFd]) -> Result<(), libc::c_int> {
    for fd in fds.iter_mut() {
        if *fd < STDIO_END {
            let moved = libc::fcntl(*fd, libc::F_DUPFD_CLOEXEC, STDIO_END);
            if moved < 0 {
                return Err(last_errno());
            }
            libc::close(*fd);
            *fd = moved;
        }
    }
    Ok(())
}

#[cfg(target_os = "macos")]
unsafe fn close_unlisted_macos(keep: &[RawFd; MONITOR_FD_COUNT]) {
    let pid = libc::getpid();
    let mut entries = [libc::proc_fdinfo {
        proc_fd: 0,
        proc_fdtype: 0,
    }; 256];
    let buf_bytes = std::mem::size_of_val(&entries) as libc::c_int;
    let entry_size = std::mem::size_of::<libc::proc_fdinfo>() as libc::c_int;
    loop {
        let written = libc::proc_pidinfo(
            pid,
            libc::PROC_PIDLISTFDS,
            0,
            entries.as_mut_ptr().cast(),
            buf_bytes,
        );
        if written <= 0 {
            close_except_by_rlimit(keep);
            return;
        }
        let count = ((written / entry_size) as usize).min(entries.len());
        let mut closed_any = false;
        for entry in entries.iter().take(count) {
            let fd = entry.proc_fd;
            if !is_kept(fd, keep) && libc::close(fd) == 0 {
                closed_any = true;
            }
        }
        if !closed_any || count < entries.len() {
            return;
        }
    }
}

#[cfg(target_os = "macos")]
fn is_kept(fd: RawFd, keep: &[RawFd; MONITOR_FD_COUNT]) -> bool {
    keep.contains(&fd)
}

#[cfg(target_os = "macos")]
unsafe fn close_except_by_rlimit(keep: &[RawFd; MONITOR_FD_COUNT]) {
    let max_fd = rlimit_max_fd();
    for fd in 0..max_fd {
        if !is_kept(fd, keep) {
            libc::close(fd);
        }
    }
}

#[cfg(not(target_os = "macos"))]
unsafe fn compact_monitor_fds(fds: &mut [RawFd; MONITOR_FD_COUNT]) -> Result<(), libc::c_int> {
    for fd in fds.iter_mut() {
        if *fd < MONITOR_FD_END {
            let moved = libc::fcntl(*fd, libc::F_DUPFD_CLOEXEC, MONITOR_FD_END);
            if moved < 0 {
                return Err(last_errno());
            }
            libc::close(*fd);
            *fd = moved;
        }
    }
    for (idx, fd) in fds.iter_mut().enumerate() {
        let target = STDIO_END + idx as RawFd;
        if dup2_retry(*fd, target) < 0 {
            return Err(last_errno());
        }
        if libc::fcntl(target, libc::F_SETFD, libc::FD_CLOEXEC) < 0 {
            return Err(last_errno());
        }
        libc::close(*fd);
        *fd = target;
    }
    Ok(())
}

#[cfg(target_os = "linux")]
unsafe fn close_fds_from(min_fd: RawFd) {
    let flags: libc::c_uint = 0;
    let rc = libc::syscall(
        libc::SYS_close_range,
        min_fd as libc::c_uint,
        libc::c_uint::MAX,
        flags,
    );
    if rc == 0 {
        return;
    }
    if close_fds_from_proc(min_fd) {
        return;
    }
    close_fds_by_rlimit(min_fd);
}

#[cfg(target_os = "linux")]
unsafe fn close_fds_from_proc(min_fd: RawFd) -> bool {
    let dir_fd = libc::open(
        c"/proc/self/fd".as_ptr(),
        libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC,
    );
    if dir_fd < 0 {
        return false;
    }
    let mut buf = [0u8; 4096];
    loop {
        let n = libc::syscall(libc::SYS_getdents64, dir_fd, buf.as_mut_ptr(), buf.len());
        if n < 0 {
            libc::close(dir_fd);
            return false;
        }
        if n == 0 {
            break;
        }
        let limit = (n as usize).min(buf.len());
        let mut pos = 0usize;
        while pos + 19 <= limit {
            let reclen = u16::from_ne_bytes([buf[pos + 16], buf[pos + 17]]) as usize;
            if reclen < 19 || pos + reclen > limit {
                break;
            }
            if let Some(fd) = parse_fd_name(&buf[pos + 19..pos + reclen])
                .filter(|&fd| fd >= min_fd && fd != dir_fd)
            {
                libc::close(fd);
            }
            pos += reclen;
        }
    }
    libc::close(dir_fd);
    true
}

#[cfg(target_os = "linux")]
fn parse_fd_name(bytes: &[u8]) -> Option<RawFd> {
    let mut value: i64 = 0;
    let mut saw_digit = false;
    for &b in bytes {
        if b == 0 {
            break;
        }
        if !b.is_ascii_digit() {
            return None;
        }
        saw_digit = true;
        value = value.checked_mul(10)?.checked_add((b - b'0') as i64)?;
        if value > RawFd::MAX as i64 {
            return None;
        }
    }
    saw_digit.then_some(value as RawFd)
}

#[cfg(not(any(target_os = "linux", target_os = "macos")))]
unsafe fn close_fds_from(min_fd: RawFd) {
    close_fds_by_rlimit(min_fd);
}

#[cfg(not(target_os = "macos"))]
unsafe fn close_fds_by_rlimit(min_fd: RawFd) {
    let max_fd = rlimit_max_fd();
    for fd in min_fd..max_fd {
        libc::close(fd);
    }
}

unsafe fn rlimit_max_fd() -> RawFd {
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    if libc::getrlimit(libc::RLIMIT_NOFILE, &mut limit) == 0 {
        limit.rlim_cur.min(65536) as RawFd
    } else {
        1024
    }
}
