//! Signal mask and disposition helpers for `unix_detach`.

use std::io;
use std::os::fd::RawFd;
use std::sync::atomic::{AtomicI32, Ordering};

use super::sys::{last_errno, set_errno};

static SIGCHLD_PIPE_FD: AtomicI32 = AtomicI32::new(-1);

pub(super) fn block_all_signals() -> io::Result<libc::sigset_t> {
    let mut all: libc::sigset_t = unsafe { std::mem::zeroed() };
    let mut saved: libc::sigset_t = unsafe { std::mem::zeroed() };
    if unsafe { libc::sigfillset(&mut all) } != 0 {
        return Err(io::Error::last_os_error());
    }
    let rc = unsafe { libc::pthread_sigmask(libc::SIG_SETMASK, &all, &mut saved) };
    if rc != 0 {
        return Err(io::Error::from_raw_os_error(rc));
    }
    Ok(saved)
}

pub(super) fn restore_signal_mask(saved: &libc::sigset_t) {
    unsafe {
        libc::pthread_sigmask(libc::SIG_SETMASK, saved, std::ptr::null_mut());
    }
}

extern "C" fn sigchld_handler(_: libc::c_int) {
    let saved = last_errno();
    let fd = SIGCHLD_PIPE_FD.load(Ordering::Relaxed);
    if fd >= 0 {
        let byte = 0u8;
        unsafe {
            libc::write(fd, (&byte as *const u8).cast(), 1);
        }
    }
    set_errno(saved);
}

pub(super) unsafe fn install_sigchld_handler(sig_w: RawFd) {
    SIGCHLD_PIPE_FD.store(sig_w, Ordering::Relaxed);
    let mut action: libc::sigaction = std::mem::zeroed();
    action.sa_sigaction = sigchld_handler as *const () as usize;
    action.sa_flags = libc::SA_NOCLDSTOP;
    libc::sigemptyset(&mut action.sa_mask);
    libc::sigaction(libc::SIGCHLD, &action, std::ptr::null_mut());

    let mut mask: libc::sigset_t = std::mem::zeroed();
    libc::sigemptyset(&mut mask);
    libc::sigaddset(&mut mask, libc::SIGCHLD);
    libc::sigprocmask(libc::SIG_UNBLOCK, &mask, std::ptr::null_mut());
}

pub(super) unsafe fn ignore_signal(sig: libc::c_int) {
    let mut action: libc::sigaction = std::mem::zeroed();
    action.sa_sigaction = libc::SIG_IGN;
    libc::sigemptyset(&mut action.sa_mask);
    libc::sigaction(sig, &action, std::ptr::null_mut());
}

pub(super) unsafe fn reset_signal_default(sig: libc::c_int) {
    let mut action: libc::sigaction = std::mem::zeroed();
    action.sa_sigaction = libc::SIG_DFL;
    libc::sigemptyset(&mut action.sa_mask);
    libc::sigaction(sig, &action, std::ptr::null_mut());
}

pub(super) unsafe fn reset_caught_signals() {
    for sig in 1..=31 {
        if sig == libc::SIGKILL || sig == libc::SIGSTOP {
            continue;
        }
        let mut current: libc::sigaction = std::mem::zeroed();
        if libc::sigaction(sig, std::ptr::null(), &mut current) == 0
            && current.sa_sigaction != libc::SIG_DFL
            && current.sa_sigaction != libc::SIG_IGN
        {
            reset_signal_default(sig);
        }
    }
}

pub(super) unsafe fn clear_signal_mask() {
    let mut empty: libc::sigset_t = std::mem::zeroed();
    libc::sigemptyset(&mut empty);
    libc::sigprocmask(libc::SIG_SETMASK, &empty, std::ptr::null_mut());
}
