//! Post-fork async-signal-safe lifecycle for POSIX shared-server reparenting.

use std::os::fd::RawFd;

use super::exec::PreparedExec;
use super::fds::{move_fds_above_stdio, prepare_monitor_fds, MONITOR_FD_COUNT};
use super::signals::{
    clear_signal_mask, ignore_signal, install_sigchld_handler, reset_caught_signals,
    reset_signal_default,
};
use super::sys::{
    create_pipe_raw, dup2_retry, last_errno, read_exact_nosig, reap_blocking, try_reap,
    write_all_raw, write_start, Reap,
};
use super::{START_ERR, START_OK};

pub(super) unsafe fn run_intermediate(
    fds: [RawFd; MONITOR_FD_COUNT],
    prepared: &mut PreparedExec,
) -> ! {
    libc::setsid();
    let w = libc::fork();
    if w < 0 {
        write_start(fds[1], START_ERR, last_errno().to_ne_bytes());
        libc::_exit(0);
    }
    if w > 0 {
        libc::_exit(0);
    }
    run_monitor(fds, prepared)
}

unsafe fn run_monitor(mut fds: [RawFd; MONITOR_FD_COUNT], prepared: &mut PreparedExec) -> ! {
    if let Err(errno) = prepare_monitor_fds(&mut fds) {
        write_start(fds[1], START_ERR, errno.to_ne_bytes());
        libc::_exit(0);
    }
    let [devnull, start_w, status_w, detach_r] = fds;
    let (exec_r, exec_w) = match create_pipe_raw(false) {
        Ok(pair) => pair,
        Err(errno) => {
            write_start(start_w, START_ERR, errno.to_ne_bytes());
            libc::_exit(0);
        }
    };
    let (sig_r, sig_w) = match create_pipe_raw(true) {
        Ok(pair) => pair,
        Err(errno) => {
            write_start(start_w, START_ERR, errno.to_ne_bytes());
            libc::_exit(0);
        }
    };
    let mut internal_fds = [exec_r, exec_w, sig_r, sig_w];
    if let Err(errno) = move_fds_above_stdio(&mut internal_fds) {
        write_start(start_w, START_ERR, errno.to_ne_bytes());
        libc::_exit(0);
    }
    let [exec_r, exec_w, sig_r, sig_w] = internal_fds;
    ignore_signal(libc::SIGPIPE);
    install_sigchld_handler(sig_w);

    let s = libc::fork();
    if s < 0 {
        write_start(start_w, START_ERR, last_errno().to_ne_bytes());
        libc::_exit(0);
    }
    if s == 0 {
        run_server(devnull, exec_w, prepared);
    }

    libc::close(devnull);
    libc::close(exec_w);

    let mut exec_buf = [0u8; 4];
    let exec_got = read_exact_nosig(exec_r, &mut exec_buf);
    libc::close(exec_r);
    if exec_got == 4 {
        reap_blocking(s);
        write_start(start_w, START_ERR, exec_buf);
        libc::_exit(0);
    }

    write_start(start_w, START_OK, (s as u32).to_ne_bytes());
    libc::close(start_w);

    monitor_loop(s, status_w, detach_r, sig_r)
}

unsafe fn run_server(devnull: RawFd, exec_w: RawFd, prepared: &mut PreparedExec) -> ! {
    libc::setsid();
    reset_caught_signals();
    reset_signal_default(libc::SIGPIPE);
    reset_signal_default(libc::SIGCHLD);
    clear_signal_mask();

    for target in 0..=2 {
        if devnull == target {
            if libc::fcntl(target, libc::F_SETFD, 0) < 0 {
                write_all_raw(exec_w, &last_errno().to_ne_bytes());
                libc::_exit(127);
            }
        } else if dup2_retry(devnull, target) < 0 {
            write_all_raw(exec_w, &last_errno().to_ne_bytes());
            libc::_exit(127);
        }
    }

    if libc::chdir(prepared.cwd.as_ptr()) != 0 {
        write_all_raw(exec_w, &last_errno().to_ne_bytes());
        libc::_exit(127);
    }

    let mut deferred_err: Option<libc::c_int> = None;
    for &candidate in &prepared.candidate_ptrs {
        libc::execve(
            candidate,
            prepared.argv_ptrs.as_ptr(),
            prepared.envp_ptrs.as_ptr(),
        );
        let err = last_errno();
        if err == libc::ENOEXEC {
            prepared.sh_argv_ptrs[1] = candidate;
            libc::execve(
                c"/bin/sh".as_ptr(),
                prepared.sh_argv_ptrs.as_ptr(),
                prepared.envp_ptrs.as_ptr(),
            );
            write_all_raw(exec_w, &last_errno().to_ne_bytes());
            libc::_exit(127);
        }
        if prepared.explicit_path {
            write_all_raw(exec_w, &err.to_ne_bytes());
            libc::_exit(127);
        }
        match err {
            libc::ENOENT | libc::ENOTDIR => continue,
            libc::EACCES
            | libc::EPERM
            | libc::EISDIR
            | libc::ELOOP
            | libc::ENAMETOOLONG
            | libc::ESTALE => {
                if deferred_err.is_none() {
                    deferred_err = Some(err);
                }
                continue;
            }
            _ => {
                write_all_raw(exec_w, &err.to_ne_bytes());
                libc::_exit(127);
            }
        }
    }
    let final_err = deferred_err.unwrap_or(libc::ENOENT);
    write_all_raw(exec_w, &final_err.to_ne_bytes());
    libc::_exit(127);
}

unsafe fn monitor_loop(
    server_pid: libc::pid_t,
    status_w: RawFd,
    detach_r: RawFd,
    sig_r: RawFd,
) -> ! {
    loop {
        match try_reap(server_pid) {
            Reap::Exited(raw_status) => {
                write_all_raw(status_w, &raw_status.to_ne_bytes());
                libc::_exit(0);
            }
            Reap::Gone => libc::_exit(0),
            Reap::Running => {}
        }
        let mut fds = [
            libc::pollfd {
                fd: detach_r,
                events: libc::POLLIN,
                revents: 0,
            },
            libc::pollfd {
                fd: sig_r,
                events: libc::POLLIN,
                revents: 0,
            },
        ];
        let ready = libc::poll(fds.as_mut_ptr(), 2, -1);
        if ready < 0 {
            if last_errno() == libc::EINTR {
                continue;
            }
            libc::_exit(0);
        }
        if (fds[1].revents & libc::POLLIN) != 0 {
            let mut drain = [0u8; 64];
            while libc::read(sig_r, drain.as_mut_ptr().cast(), drain.len()) > 0 {}
        }
        match try_reap(server_pid) {
            Reap::Exited(raw_status) => {
                write_all_raw(status_w, &raw_status.to_ne_bytes());
                libc::_exit(0);
            }
            Reap::Gone => libc::_exit(0),
            Reap::Running => {}
        }
        let detach_events = libc::POLLIN | libc::POLLHUP | libc::POLLERR | libc::POLLNVAL;
        if (fds[0].revents & detach_events) != 0 {
            libc::_exit(0);
        }
    }
}
