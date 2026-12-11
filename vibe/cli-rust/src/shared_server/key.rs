//! The rendezvous key that decides which CLIs share a server (ADR 0023).

use std::ffi::OsString;
use std::path::{Component, Path, PathBuf};

use sha2::{Digest, Sha256};

/// The key's fields, in hashing order.
pub struct KeyFields<'a> {
    pub user: &'a str,
    pub vibe_home: &'a str,
    pub build: &'a str,
    pub machine_id: &'a str,
    pub boot_id: &'a str,
    pub mount_namespace: &'a str,
}

/// First 16 hex of the SHA-256 of the fields, each UTF-8 and NUL-terminated.
pub fn rendezvous_key(fields: &KeyFields) -> String {
    let mut digest = Sha256::new();
    for field in [
        fields.user,
        fields.vibe_home,
        fields.build,
        fields.machine_id,
        fields.boot_id,
        fields.mount_namespace,
    ] {
        digest.update(field.as_bytes());
        digest.update([0]);
    }
    let hex: String = digest
        .finalize()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    hex[..16].to_owned()
}

/// The view of the file system a server serves: the inode of Linux's mount namespace, in decimal;
/// on Windows, the logon session ([`logon_session_hex`]), since drive letters, network credentials
/// and the desktop are per logon session; empty elsewhere or when it cannot be read.
pub fn mount_namespace() -> String {
    #[cfg(target_os = "linux")]
    {
        use std::os::unix::fs::MetadataExt;
        if let Ok(meta) = std::fs::metadata("/proc/self/ns/mnt") {
            return meta.ino().to_string();
        }
    }
    #[cfg(windows)]
    {
        if let Ok(session) = super::win::current_logon_session() {
            return session;
        }
    }
    String::new()
}

/// A logon session id (a LUID) as the key holds it, as the server writes it: 16 lowercase hex
/// digits, its high part then its low part, each as an unsigned 32-bit number.
pub fn logon_session_hex(high_part: i32, low_part: u32) -> String {
    format!(
        "{:016x}",
        (u64::from(high_part as u32) << 32) | u64::from(low_part)
    )
}

/// Python's `os.path.realpath` (non-strict): symlinks resolved, case kept.
/// `canonicalize` may change the case on macOS, so the server's key could differ.
pub fn py_realpath(path: &Path, cwd: &Path) -> PathBuf {
    let mut pending: Vec<OsString> = Vec::new();
    push_components(&mut pending, path);
    let mut resolved = if path.is_absolute() {
        PathBuf::from("/")
    } else {
        cwd.to_path_buf()
    };
    let mut hops = 0;
    while let Some(part) = pending.pop() {
        if part == "." || part.is_empty() {
            continue;
        }
        if part == ".." {
            resolved.pop();
            continue;
        }
        let candidate = resolved.join(&part);
        let target = match std::fs::symlink_metadata(&candidate) {
            Ok(meta) if meta.file_type().is_symlink() && hops < 40 => {
                std::fs::read_link(&candidate).ok()
            }
            _ => None,
        };
        match target {
            Some(target) => {
                hops += 1;
                if target.is_absolute() {
                    resolved = PathBuf::from("/");
                }
                push_components(&mut pending, &target);
            }
            None => resolved = candidate,
        }
    }
    resolved
}

/// Push `path`'s components so the first one pops first.
fn push_components(pending: &mut Vec<OsString>, path: &Path) {
    let parts: Vec<OsString> = path
        .components()
        .filter_map(|component| match component {
            Component::Normal(part) => Some(part.to_owned()),
            Component::ParentDir => Some("..".into()),
            Component::CurDir => Some(".".into()),
            Component::RootDir | Component::Prefix(_) => None,
        })
        .collect();
    pending.extend(parts.into_iter().rev());
}
