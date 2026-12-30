//! The run directory that holds the socket (POSIX) and the locks, with P2's checks, and the
//! spawn lock. On Windows it is always `$VIBE_HOME\run`, created owner-only, and the server
//! checks it.

use std::fs::File;
#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
#[cfg(unix)]
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};

use super::endpoint::{published_path, SharedEndpoint};

/// The longest socket path the contract allows in `$VIBE_HOME/run`.
pub const MAX_SOCKET_PATH: usize = 100;
#[cfg(unix)]
const RUN_DIR_MODE: u32 = 0o700;

/// Where a client and the server of one rendezvous key meet: the run directory that holds the
/// key's spawn lock (and its socket on POSIX). Where clients reach the server is its
/// [`address`](Self::address).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Rendezvous {
    pub run_dir: PathBuf,
    pub key: String,
}

impl Rendezvous {
    pub fn socket(&self) -> PathBuf {
        self.run_dir.join(format!("{}.sock", self.key))
    }

    pub fn spawn_lock(&self) -> PathBuf {
        self.run_dir.join(format!("{}.spawn.lock", self.key))
    }

    pub fn server_lock(&self) -> PathBuf {
        self.run_dir.join(format!("{}.lock", self.key))
    }

    /// Where clients find the server: the socket on POSIX, the published pipe name on Windows.
    pub fn address(&self, vibe_home: &Path) -> SharedEndpoint {
        if cfg!(windows) {
            SharedEndpoint::Published(published_path(vibe_home, &self.key))
        } else {
            SharedEndpoint::Socket(self.socket())
        }
    }
}

/// Windows: `$VIBE_HOME\run`, which holds the locks and the server's folder, but no socket.
pub fn windows_run_dir(vibe_home: &Path) -> PathBuf {
    vibe_home.join("run")
}

/// `$VIBE_HOME/run` on a local file system with a short enough socket path, else `/tmp/vibe-<uid>`
/// (`uid` in decimal).
pub fn choose_run_dir(vibe_home: &Path, key: &str, uid: &str, home_is_local: bool) -> PathBuf {
    let run_dir = vibe_home.join("run");
    let socket = run_dir.join(format!("{key}.sock"));
    if home_is_local && socket.as_os_str().len() <= MAX_SOCKET_PATH {
        return run_dir;
    }
    PathBuf::from(format!("/tmp/vibe-{uid}"))
}

/// Whether `path` sits on a local file system, so its socket and locks behave.
#[cfg(unix)]
pub fn is_local_fs(path: &Path) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let Ok(c_path) = std::ffi::CString::new(path.as_os_str().as_bytes()) else {
        return false;
    };
    let mut stat: libc::statfs = unsafe { std::mem::zeroed() };
    // SAFETY: a valid NUL-terminated path and a zeroed out-struct.
    if unsafe { libc::statfs(c_path.as_ptr(), &mut stat) } != 0 {
        return false;
    }
    is_local_statfs(&stat)
}

#[cfg(target_os = "macos")]
fn is_local_statfs(stat: &libc::statfs) -> bool {
    stat.f_flags & (libc::MNT_LOCAL as u32) != 0
}

#[cfg(all(unix, not(target_os = "macos")))]
#[allow(
    clippy::unnecessary_cast,
    reason = "`f_type` is `i64` on 64-bit glibc but `u32` or `i32` on other libcs"
)]
fn is_local_statfs(stat: &libc::statfs) -> bool {
    // Magic numbers are 32 bits: a 32-bit glibc's `i32` would sign-extend CIFS and SMB2.
    is_local_linux_fs_type(stat.f_type as u32)
}

/// Linux network and user-space file systems, where sockets and locks are unreliable.
pub fn is_local_linux_fs_type(f_type: u32) -> bool {
    const REMOTE: [u32; 10] = [
        0x6969,     // NFS
        0x517B,     // SMB
        0xFF534D42, // CIFS
        0xFE534D42, // SMB2
        0x0BD00BD0, // Lustre
        0x47504653, // GPFS
        0x5346414F, // AFS
        0x00C36400, // Ceph
        0x01021997, // 9p
        0x65735546, // FUSE
    ];
    !REMOTE.contains(&f_type)
}

/// Create `run_dir` owner-only if missing, then require P2's checks; the error says why not.
#[cfg(unix)]
pub fn prepare(run_dir: &Path, vibe_home: &Path, euid: u32) -> Result<(), String> {
    check_owner(vibe_home, euid)?;
    match std::fs::DirBuilder::new()
        .mode(RUN_DIR_MODE)
        .create(run_dir)
    {
        Ok(()) => {
            // Only one this process just made: the umask may have narrowed it.
            let _ =
                std::fs::set_permissions(run_dir, std::fs::Permissions::from_mode(RUN_DIR_MODE));
        }
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(error) => return Err(format!("{} cannot be created: {error}", run_dir.display())),
    }
    check(run_dir, euid)
}

#[cfg(unix)]
fn check_owner(vibe_home: &Path, euid: u32) -> Result<(), String> {
    let meta = std::fs::metadata(vibe_home)
        .map_err(|error| format!("{} cannot be read: {error}", vibe_home.display()))?;
    if meta.uid() != euid {
        return Err(format!(
            "{} belongs to uid {}, not to uid {euid}",
            vibe_home.display(),
            meta.uid()
        ));
    }
    Ok(())
}

/// A real directory, not a symlink, owned by `euid`, with mode exactly 0700.
#[cfg(unix)]
pub fn check(run_dir: &Path, euid: u32) -> Result<(), String> {
    let shown = run_dir.display();
    let meta = std::fs::symlink_metadata(run_dir)
        .map_err(|error| format!("{shown} cannot be read: {error}"))?;
    if meta.file_type().is_symlink() {
        return Err(format!("{shown} is a symbolic link"));
    }
    if !meta.is_dir() {
        return Err(format!("{shown} is not a directory"));
    }
    if meta.uid() != euid {
        return Err(format!(
            "{shown} belongs to uid {}, not to uid {euid}",
            meta.uid()
        ));
    }
    let mode = meta.mode() & 0o7777;
    if mode != RUN_DIR_MODE {
        return Err(format!("{shown} has mode {mode:o}, not 700"));
    }
    Ok(())
}

/// The CLI's spawn lock, held while it starts and waits for the server.
pub struct SpawnLock(#[allow(dead_code)] File);

/// Windows: create `run_dir` with P9a's owner-only descriptor if missing. An existing one is
/// the server's to check: it refuses a bad one with 78, whose reason the fallback line shows.
#[cfg(windows)]
pub fn prepare_windows(run_dir: &Path, user_sid: &str) -> Result<(), String> {
    let sddl = super::endpoint::owner_only_dir_sddl(user_sid);
    match super::win::create_directory(run_dir, &sddl) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => Ok(()),
        Err(error) => Err(format!("{} cannot be created: {error}", run_dir.display())),
    }
}

/// Take `<key>.spawn.lock` without waiting; `None` when another CLI holds it.
#[cfg(windows)]
pub fn try_spawn_lock(path: &Path) -> std::io::Result<Option<SpawnLock>> {
    let file = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(path)?;
    match file.try_lock() {
        Ok(()) => Ok(Some(SpawnLock(file))),
        Err(std::fs::TryLockError::WouldBlock) => Ok(None),
        Err(std::fs::TryLockError::Error(error)) => Err(error),
    }
}

/// Take `<key>.spawn.lock` without waiting; `None` when another CLI holds it.
#[cfg(unix)]
pub fn try_spawn_lock(path: &Path) -> std::io::Result<Option<SpawnLock>> {
    let file = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)?;
    // SAFETY: a descriptor this function owns.
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
        return Ok(Some(SpawnLock(file)));
    }
    let error = std::io::Error::last_os_error();
    if error.raw_os_error() == Some(libc::EWOULDBLOCK) {
        return Ok(None);
    }
    Err(error)
}
