//! The live shared app servers of this Vibe home, machine and boot, from their registrations.

use std::path::{Path, PathBuf};

use serde::Deserialize;

use super::host_ids;

/// The `role` a shared app server registers with.
pub const SHARED_ROLE: &str = "cli-shared";

/// Where every multiplexed app server of the Vibe home registers.
pub fn registry_dir(vibe_home: &Path) -> PathBuf {
    vibe_home.join("active").join("app-servers")
}

/// The machine and boot a registration must name to be this host's.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Host {
    pub machine_id: String,
    pub boot_id: String,
}

impl Host {
    pub fn current() -> Self {
        Self {
            machine_id: host_ids::machine_id(),
            boot_id: host_ids::boot_id(),
        }
    }
}

/// A shared app server's registration, whose lock its process held when read.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SharedServerEntry {
    pub pid: u32,
    pub build: String,
    pub endpoint: PathBuf,
    /// Milliseconds since the Unix epoch.
    pub started_at: Option<i64>,
    /// Held by the server process until it exits.
    pub lock: PathBuf,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Registration {
    #[serde(rename = "process_id")]
    pid: u32,
    role: Option<String>,
    build: Option<String>,
    endpoint: Option<String>,
    started_at: Option<i64>,
    machine_id: Option<String>,
    boot_id: Option<String>,
}

/// What the registry holds for this host: the live shared servers, oldest first, and the
/// registrations that cannot be read while their lock is held or cannot be probed, each a
/// server that may be running and that this cannot see.
#[derive(Debug, Default)]
pub struct Registry {
    pub servers: Vec<SharedServerEntry>,
    pub unreadable: Vec<Unreadable>,
}

/// A registration that cannot be read, and why.
#[derive(Debug)]
pub struct Unreadable {
    pub path: PathBuf,
    pub error: std::io::Error,
}

impl Registry {
    /// Whether a server may be running: one is live, or one cannot be read.
    pub fn any(&self) -> bool {
        !self.servers.is_empty() || !self.unreadable.is_empty()
    }
}

/// The shared servers registered in `dir` by `host`. Registrations of another machine or boot
/// (a Vibe home on a network file system) and those whose lock is free (a process that died)
/// are skipped. A missing `dir` means none was started. A `dir` that cannot be read is an
/// error, since it may hide running servers.
pub fn shared_servers(dir: &Path, host: &Host) -> std::io::Result<Registry> {
    let entries = match std::fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Ok(Registry::default())
        }
        Err(error) => {
            return Err(std::io::Error::new(
                error.kind(),
                format!(
                    "cannot read the shared app servers' registry {}: {error}",
                    dir.display()
                ),
            ))
        }
    };
    let mut registry = Registry::default();
    for path in entries.flatten().map(|entry| entry.path()) {
        if path.extension().is_none_or(|extension| extension != "json") {
            continue;
        }
        match shared_entry(&path, host) {
            Ok(Some(entry)) if lock_is_held(&entry.lock) => registry.servers.push(entry),
            Ok(_) => {}
            // Its server writes it whole once it holds the lock, so a held lock means a running
            // server this cannot see.
            Err(error) if !matches!(lock_state(&path.with_extension("lock")), LockState::Free) => {
                registry.unreadable.push(Unreadable { path, error });
            }
            Err(_) => {}
        }
    }
    registry
        .servers
        .sort_by_key(|entry| (entry.started_at, entry.pid));
    registry.unreadable.sort_by(|a, b| a.path.cmp(&b.path));
    Ok(registry)
}

/// The shared server `path` registers for `host`, if any. A registration removed meanwhile is
/// none: its server is exiting.
fn shared_entry(path: &Path, host: &Host) -> std::io::Result<Option<SharedServerEntry>> {
    let bytes = match std::fs::read(path) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error),
    };
    let registration: Registration = serde_json::from_slice(&bytes)
        .map_err(|error| std::io::Error::new(std::io::ErrorKind::InvalidData, error))?;
    if registration.role.as_deref() != Some(SHARED_ROLE)
        || registration.machine_id.as_deref() != Some(host.machine_id.as_str())
        || registration.boot_id.as_deref() != Some(host.boot_id.as_str())
    {
        return Ok(None);
    }
    let Some(endpoint) = registration.endpoint else {
        return Ok(None);
    };
    Ok(Some(SharedServerEntry {
        pid: registration.pid,
        build: registration.build.unwrap_or_default(),
        endpoint: PathBuf::from(endpoint),
        started_at: registration.started_at,
        lock: path.with_extension("lock"),
    }))
}

/// Whether a process holds a registration's OS lock.
#[derive(Debug)]
pub enum LockState {
    Held,
    Free,
    /// The probe failed: the lock may or may not be held.
    Unknown(std::io::Error),
}

/// A registration counts as live unless its lock is known to be free.
pub fn lock_is_held(lock: &Path) -> bool {
    !matches!(lock_state(lock), LockState::Free)
}

/// Probe `lock` as `is_locked` in `_left_turns_claim.py` does: a missing file is free, and only
/// a lock another holder has (`EWOULDBLOCK`) is held.
#[cfg(unix)]
pub fn lock_state(lock: &Path) -> LockState {
    match open_lock(lock) {
        Ok(Some(file)) => probe(&file),
        Ok(None) => LockState::Free,
        Err(error) => LockState::Unknown(error),
    }
}

/// Open a registration's lock to probe it; `None` when it does not exist. Read-write on purpose:
/// on NFS, flock is emulated with fcntl, and an exclusive probe on a read-only fd fails with
/// EBADF, so every lock would read "unknown". A lock file that cannot be opened for writing is
/// an error, which never gets a signal. A link is not followed (`ELOOP`), and the open never
/// blocks on a FIFO or a tty.
#[cfg(unix)]
pub fn open_lock(lock: &Path) -> std::io::Result<Option<std::fs::File>> {
    use std::os::unix::fs::OpenOptionsExt;

    match std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(lock)
    {
        Ok(file) => Ok(Some(file)),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error),
    }
}

/// Whether another holder has the lock `file` is open on.
#[cfg(unix)]
pub fn probe(file: &std::fs::File) -> LockState {
    use std::os::fd::AsRawFd;

    // SAFETY: `file` stays open across both calls.
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        let error = std::io::Error::last_os_error();
        return match error.raw_os_error() {
            Some(libc::EWOULDBLOCK) => LockState::Held,
            _ => LockState::Unknown(error),
        };
    }
    // SAFETY: as above; closing the file would release it too.
    unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_UN) };
    LockState::Free
}

/// Probe `lock` as `is_locked` in `_left_turns_claim.py` does on Windows: a missing file is free,
/// and only a lock another handle has is held. The server locks the file's first byte
/// (`msvcrt.locking`); `try_lock` asks for the whole file, so it conflicts with that byte, and is
/// released when the probe's handle closes.
#[cfg(windows)]
pub fn lock_state(lock: &Path) -> LockState {
    let file = match std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(lock)
    {
        Ok(file) => file,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return LockState::Free,
        Err(error) => return LockState::Unknown(error),
    };
    match file.try_lock() {
        Ok(()) => LockState::Free,
        Err(std::fs::TryLockError::WouldBlock) => LockState::Held,
        Err(std::fs::TryLockError::Error(error)) => LockState::Unknown(error),
    }
}
