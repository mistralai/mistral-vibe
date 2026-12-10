//! `vibe stop --force` on a server that does not answer: signal only the pid of a registration
//! whose lock is known to be held, never a process name. On Windows it ends no process yet: it
//! names the pid to end.

use std::io::{self, Write};
use std::path::Path;
use std::time::Duration;

use super::registry::{lock_state, LockState, SharedServerEntry};
#[cfg(unix)]
use super::registry::{open_lock, probe};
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
/// this user owns, a regular file with one link that this user owns. It is opened once, without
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
        Ok(meta) if meta.uid() != euid => {
            return Err(format!(
                "its registry {} belongs to another user (uid {})",
                registry.display(),
                meta.uid()
            ));
        }
        Ok(_) => {}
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

/// Windows: no signal ends a server yet; say which process to end, and that it was not stopped.
#[cfg(windows)]
pub async fn terminate(
    entry: &SharedServerEntry,
    _timings: StopTimings,
    out: &mut dyn Write,
) -> io::Result<bool> {
    writeln!(
        out,
        "`vibe stop --force` cannot end a server on Windows yet: end pid {} (`Stop-Process -Id {}`), then run `vibe status`.",
        entry.pid, entry.pid
    )?;
    Ok(false)
}
