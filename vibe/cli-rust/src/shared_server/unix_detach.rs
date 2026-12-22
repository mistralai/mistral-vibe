//! Double-fork POSIX spawner that reparents the shared server off the CLI's PPID tree.

mod child;
mod exec;
mod fds;
mod signals;
mod sys;

use std::ffi::OsString;
use std::io;
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::process::ExitStatusExt;
use std::path::Path;
use std::process::ExitStatus;
use std::time::Duration;

use exec::PreparedExec;

const START_OK: u8 = 0;
const START_ERR: u8 = 1;
const START_TIMEOUT: Duration = Duration::from_secs(10);
const DETACH_DRAIN_TIMEOUT: Duration = Duration::from_secs(2);

pub struct DetachedChild {
    pid: u32,
    status_r: Option<OwnedFd>,
    detach_w: Option<OwnedFd>,
    status_buf: [u8; 4],
    status_len: usize,
    exited: Option<ExitStatus>,
}

impl DetachedChild {
    pub fn id(&self) -> u32 {
        self.pid
    }

    pub fn try_wait(&mut self) -> io::Result<Option<ExitStatus>> {
        if let Some(status) = self.exited {
            return Ok(Some(status));
        }
        let Some(fd) = self.status_r.as_ref().map(AsRawFd::as_raw_fd) else {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "detached server monitor already closed",
            ));
        };
        while self.status_len < self.status_buf.len() {
            let remaining = &mut self.status_buf[self.status_len..];
            let n = unsafe { libc::read(fd, remaining.as_mut_ptr().cast(), remaining.len()) };
            if n > 0 {
                self.status_len += n as usize;
                continue;
            }
            if n == 0 {
                self.status_r.take();
                self.detach_w.take();
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "detached server monitor exited without status",
                ));
            }
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            if err.kind() == io::ErrorKind::WouldBlock {
                return Ok(None);
            }
            self.status_r.take();
            self.detach_w.take();
            return Err(err);
        }
        Ok(Some(self.finish_status()))
    }

    pub fn wait(&mut self) -> io::Result<ExitStatus> {
        if let Some(status) = self.exited {
            return Ok(status);
        }
        loop {
            if let Some(status) = self.try_wait()? {
                return Ok(status);
            }
            let Some(fd) = self.status_r.as_ref().map(AsRawFd::as_raw_fd) else {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "detached server monitor already closed",
                ));
            };
            let mut pfd = libc::pollfd {
                fd,
                events: libc::POLLIN,
                revents: 0,
            };
            let ready = unsafe { libc::poll(&mut pfd, 1, -1) };
            if ready < 0 {
                let err = io::Error::last_os_error();
                if err.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                self.status_r.take();
                self.detach_w.take();
                return Err(err);
            }
        }
    }

    pub(super) fn detach(mut self) {
        self.detach_inner();
    }

    fn finish_status(&mut self) -> ExitStatus {
        self.status_r.take();
        self.detach_w.take();
        let status = ExitStatus::from_raw(i32::from_ne_bytes(self.status_buf));
        self.exited = Some(status);
        status
    }

    fn detach_inner(&mut self) {
        self.detach_w.take();
        if let Some(status_r) = self.status_r.take() {
            sys::drain_until_eof(status_r.as_raw_fd(), DETACH_DRAIN_TIMEOUT);
        }
    }
}

impl Drop for DetachedChild {
    fn drop(&mut self) {
        self.detach_inner();
    }
}

pub fn spawn_detached(
    program: &str,
    args: &[String],
    cwd: &Path,
    env: &[(OsString, OsString)],
) -> io::Result<DetachedChild> {
    let mut prepared = PreparedExec::new(program, args, cwd, env)?;
    let devnull = sys::open_devnull()?;
    let (start_r, start_w) = sys::create_pipe(false)?;
    let (status_r, status_w) = sys::create_pipe(false)?;
    let (detach_r, detach_w) = sys::create_pipe(false)?;

    let monitor_fds = [
        devnull.as_raw_fd(),
        start_w.as_raw_fd(),
        status_w.as_raw_fd(),
        detach_r.as_raw_fd(),
    ];

    let saved_mask = signals::block_all_signals()?;
    let m1 = unsafe { libc::fork() };
    if m1 == 0 {
        unsafe { child::run_intermediate(monitor_fds, &mut prepared) };
    }
    let fork_err = (m1 < 0).then(io::Error::last_os_error);
    signals::restore_signal_mask(&saved_mask);

    if let Some(err) = fork_err {
        return Err(err);
    }

    drop(devnull);
    drop(start_w);
    drop(status_w);
    drop(detach_r);

    sys::reap_blocking(m1);

    let mut msg = [0u8; 5];
    let got = sys::read_exact_timeout(start_r.as_raw_fd(), &mut msg, START_TIMEOUT);
    drop(start_r);

    match got {
        Ok(5) if msg[0] == START_OK => {
            sys::set_nonblock(status_r.as_raw_fd())?;
            let pid = u32::from_ne_bytes([msg[1], msg[2], msg[3], msg[4]]);
            Ok(DetachedChild {
                pid,
                status_r: Some(status_r),
                detach_w: Some(detach_w),
                status_buf: [0; 4],
                status_len: 0,
                exited: None,
            })
        }
        Ok(5) if msg[0] == START_ERR => {
            let errno = i32::from_ne_bytes([msg[1], msg[2], msg[3], msg[4]]);
            drop(detach_w);
            sys::drain_until_eof(status_r.as_raw_fd(), DETACH_DRAIN_TIMEOUT);
            Err(io::Error::from_raw_os_error(errno))
        }
        Ok(_) => {
            drop(detach_w);
            sys::drain_until_eof(status_r.as_raw_fd(), DETACH_DRAIN_TIMEOUT);
            Err(io::Error::other(
                "detached server monitor exited before reporting start",
            ))
        }
        Err(err) => {
            drop(detach_w);
            sys::drain_until_eof(status_r.as_raw_fd(), DETACH_DRAIN_TIMEOUT);
            Err(err)
        }
    }
}
