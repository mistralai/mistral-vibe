//! `vibe stop --force` on a server that does not answer: end only the pid of a registration
//! whose lock is known to be held, never a process name. SIGTERM then SIGKILL on POSIX;
//! `TerminateProcess` on Windows, on a handle opened before any check.

use std::io::{self, Write};
use std::path::Path;
use std::time::Duration;

use super::registry::{lock_state, LockState, SharedServerEntry};
#[cfg(unix)]
use super::registry::{open_lock, probe, registry_dir_problem};
use super::stop::StopTimings;
use crate::clock;

const POLL: Duration = Duration::from_millis(100);

/// Wait until `lock` is known to be free, for up to `wait`; true when it is.
pub async fn wait_until_free(lock: &Path, wait: Duration) -> bool {
    let deadline = clock::real_now() + wait;
    loop {
        if matches!(lock_state(lock), LockState::Free) {
            return true;
        }
        if clock::real_now() >= deadline {
            return false;
        }
        clock::sleep_real(POLL).await;
    }
}

#[cfg(unix)]
/// The lock's state for a signal, or why it cannot vouch for its pid. The hello checks the
/// server's uid only once connected; a server whose socket is gone or closed is vouched for by
/// its registration lock alone, so that lock must be this user's own: in a registry directory
/// with no [`registry_dir_problem`] (the check `shared_servers` makes, without changing it), a
/// regular file with one link that this user owns. It is opened once, without
/// following a link, and the file checked is the file probed.
pub fn signal_lock_state(lock: &Path) -> Result<LockState, String> {
    use std::os::unix::fs::MetadataExt;

    // SAFETY: geteuid has no preconditions.
    let euid = unsafe { libc::geteuid() };
    let registry = lock
        .parent()
        .filter(|dir| !dir.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    match std::fs::symlink_metadata(registry) {
        Ok(meta) => {
            if let Some(why) = registry_dir_problem(&meta, euid) {
                return Err(format!("its registry {}: {why}", registry.display()));
            }
        }
        Err(error) => return Ok(LockState::Unknown(error)),
    }
    let file = match open_lock(lock) {
        Ok(Some(file)) => file,
        Ok(None) => return Ok(LockState::Free),
        Err(error) if error.raw_os_error() == Some(libc::ELOOP) => {
            return Err("its lock is a symbolic link".to_owned());
        }
        Err(error) => return Ok(LockState::Unknown(error)),
    };
    let meta = match file.metadata() {
        Ok(meta) => meta,
        Err(error) => return Ok(LockState::Unknown(error)),
    };
    if !meta.file_type().is_file() {
        return Err("its lock is not a regular file".to_owned());
    }
    if meta.nlink() != 1 {
        return Err("its lock has other hard links".to_owned());
    }
    if meta.uid() != euid {
        return Err(format!(
            "its server runs as another user (uid {})",
            meta.uid()
        ));
    }
    Ok(probe(&file))
}

#[cfg(unix)]
/// SIGTERM, then SIGKILL once `timings.term` passed; true once the server's lock is free.
pub async fn terminate(
    entry: &SharedServerEntry,
    timings: StopTimings,
    out: &mut dyn Write,
) -> io::Result<bool> {
    let Some(pid) = signalable(entry.pid) else {
        writeln!(
            out,
            "Not signalling pid {}: not a server process.",
            entry.pid
        )?;
        return Ok(false);
    };
    for (signal, name, wait) in [
        (libc::SIGTERM, "SIGTERM", timings.term),
        (libc::SIGKILL, "SIGKILL", timings.kill),
    ] {
        // Just before each signal: without its lock held, the pid may be another process by now.
        match signal_lock_state(&entry.lock) {
            Err(reason) => {
                writeln!(out, "Not signalling pid {pid}: {reason}.")?;
                return Ok(false);
            }
            Ok(LockState::Held) => {}
            Ok(LockState::Free) => {
                writeln!(
                    out,
                    "Pid {pid} no longer holds its server lock: not signalling it."
                )?;
                return Ok(true);
            }
            Ok(LockState::Unknown(error)) => {
                writeln!(
                    out,
                    "Not signalling pid {pid}: cannot tell whether it still holds its server lock ({error})."
                )?;
                return Ok(false);
            }
        }
        // SAFETY: `pid` is a single positive pid, never a group or every process.
        if unsafe { libc::kill(pid, signal) } != 0 {
            let error = io::Error::last_os_error();
            if error.raw_os_error() == Some(libc::ESRCH) {
                writeln!(out, "Pid {pid} no longer exists.")?;
                return Ok(wait_until_free(&entry.lock, wait).await);
            }
            writeln!(out, "Could not send {name} to pid {pid}: {error}.")?;
            return Ok(false);
        }
        writeln!(out, "Sent {name} to pid {pid}.")?;
        if wait_until_free(&entry.lock, wait).await {
            writeln!(
                out,
                "Ended pid {pid}. `vibe --resume` lists its sessions to resume."
            )?;
            return Ok(true);
        }
    }
    writeln!(out, "Pid {pid} still runs.")?;
    Ok(false)
}

#[cfg(unix)]
fn signalable(pid: u32) -> Option<libc::pid_t> {
    let pid = libc::pid_t::try_from(pid).ok()?;
    (pid > 1 && pid as u32 != std::process::id()).then_some(pid)
}

/// The exit code a server ended by `vibe stop --force` gets on Windows.
pub const FORCED_EXIT_CODE: u32 = 1;

/// How long after its server registered a process may have started and still be that server:
/// the server registers after it starts, so only clock rounding puts its start after.
const START_SLACK_MS: i64 = 1_000;

/// What `vibe stop --force` may do, on Windows, with the process it opened for a registration's
/// pid.
#[derive(Debug, PartialEq, Eq)]
pub enum ForceCheck {
    /// End it.
    End,
    /// Its registration lock is free: its server has exited, and the pid is not its any more.
    Exited,
    /// Leave it, for this reason.
    Refuse(String),
}

/// Whether the process opened for a registration's pid is that registration's server, from what
/// was read once its handle was open (so the pid could not name another process meanwhile).
///
/// The registration lock is held only while its server runs, and the server registered its own
/// pid. So a lock still held when read after the handle was opened means the handle is that
/// server's. The process must also run as this user, and must have started before the
/// registration (a later one has a reused pid); a registration without a start time cannot show
/// that, and every shared server writes one.
pub fn force_check(
    own_user: &str,
    process_user: Result<&str, &std::io::Error>,
    created_ms: Result<i64, &std::io::Error>,
    started_at: Option<i64>,
    lock: &LockState,
) -> ForceCheck {
    match lock {
        LockState::Free => return ForceCheck::Exited,
        LockState::Unknown(error) => {
            return ForceCheck::Refuse(format!(
                "cannot tell whether it still holds its server lock ({error})"
            ))
        }
        LockState::Held => {}
    }
    match process_user {
        Err(error) => return ForceCheck::Refuse(format!("its user cannot be read ({error})")),
        Ok(user) if user != own_user => {
            return ForceCheck::Refuse(format!("it runs as another user ({user})"))
        }
        Ok(_) => {}
    }
    match (created_ms, started_at) {
        (Err(error), _) => ForceCheck::Refuse(format!("its start time cannot be read ({error})")),
        (Ok(_), None) => {
            ForceCheck::Refuse("its registration gives no start time to compare".to_owned())
        }
        (Ok(created), Some(started)) if created > started + START_SLACK_MS => ForceCheck::Refuse(
            "it started after its server registered: the pid names another process".to_owned(),
        ),
        (Ok(_), Some(_)) => ForceCheck::End,
    }
}

/// 100 ns ticks since 1601 (a Windows FILETIME), as milliseconds since the Unix epoch.
pub fn filetime_to_unix_ms(ticks: u64) -> i64 {
    const UNIX_EPOCH_TICKS: i64 = 116_444_736_000_000_000;
    (ticks as i64 - UNIX_EPOCH_TICKS) / 10_000
}

/// Windows: `TerminateProcess` on the registered pid, opened before any check and checked with
/// [`force_check`]; true once the server's lock is free. There is no graceful step: the server
/// already failed to answer, or to exit after `stop`. The processes its sessions started
/// outlive it, since it runs out of its launcher's job (in the fallback, that job kills them).
#[cfg(windows)]
pub async fn terminate(
    entry: &SharedServerEntry,
    timings: StopTimings,
    out: &mut dyn Write,
) -> io::Result<bool> {
    use super::win;
    use windows_sys::Win32::Foundation::ERROR_INVALID_PARAMETER;

    let pid = entry.pid;
    // 0 is the idle process and 4 the System process; neither is ever a server.
    if pid == 0 || pid == 4 || pid == std::process::id() {
        writeln!(out, "Not ending pid {pid}: not a server process.")?;
        return Ok(false);
    }
    // Before any check: while this handle is open, `pid` cannot be reused.
    let process = match win::open_to_terminate(pid) {
        Ok(process) => process,
        Err(error) if error.raw_os_error() == Some(ERROR_INVALID_PARAMETER as i32) => {
            writeln!(out, "Pid {pid} no longer exists.")?;
            return Ok(wait_until_free(&entry.lock, timings.kill).await);
        }
        Err(error) => {
            writeln!(out, "Not ending pid {pid}: it cannot be opened ({error}).")?;
            return Ok(false);
        }
    };
    let own_user = match win::current_user_sid() {
        Ok(user) => user,
        Err(error) => {
            writeln!(
                out,
                "Not ending pid {pid}: this user's SID cannot be read ({error})."
            )?;
            return Ok(false);
        }
    };
    let process_user = win::handle_user_sid(&process);
    let created = win::creation_time_ms(&process);
    // Read last, once the handle is open.
    let lock = lock_state(&entry.lock);
    match force_check(
        &own_user,
        process_user.as_deref(),
        created.as_ref().copied(),
        entry.started_at,
        &lock,
    ) {
        ForceCheck::End => {}
        ForceCheck::Exited => {
            writeln!(
                out,
                "Pid {pid} no longer holds its server lock: not ending it."
            )?;
            return Ok(true);
        }
        ForceCheck::Refuse(reason) => {
            writeln!(out, "Not ending pid {pid}: {reason}.")?;
            return Ok(false);
        }
    }
    if let Err(error) = win::terminate_process(&process, FORCED_EXIT_CODE) {
        // It fails (access denied) on a process that exited since the checks: then its lock
        // frees as it is released.
        if wait_until_free(&entry.lock, timings.kill).await {
            writeln!(out, "Pid {pid} exited before it was ended.")?;
            return Ok(true);
        }
        writeln!(out, "Could not end pid {pid}: {error}.")?;
        return Ok(false);
    }
    writeln!(out, "Called TerminateProcess on pid {pid}.")?;
    if wait_until_free(&entry.lock, timings.term + timings.kill).await {
        writeln!(
            out,
            "Ended pid {pid}. `vibe --resume` lists its sessions to resume."
        )?;
        return Ok(true);
    }
    writeln!(out, "Pid {pid} still holds its server lock.")?;
    Ok(false)
}
