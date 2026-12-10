//! This machine's and this boot's ids, as the shared app server computes them (`_run_dir.py`).

use std::path::Path;

/// Where Linux keeps its machine id, in order.
pub const LINUX_MACHINE_ID_FILES: [&str; 2] = ["/etc/machine-id", "/var/lib/dbus/machine-id"];

/// This machine's stable id; the host name when none can be read.
pub fn machine_id() -> String {
    let found = platform_machine_id();
    if found.is_empty() {
        host_name()
    } else {
        found
    }
}

/// This boot's id; empty when the OS has none or it cannot be read.
pub fn boot_id() -> String {
    platform_boot_id()
}

/// The first non-empty content of `files`, without surrounding whitespace; empty when none.
pub fn first_id_in(files: &[&Path]) -> String {
    files
        .iter()
        .filter_map(|file| std::fs::read_to_string(file).ok())
        .map(|content| content.trim().to_owned())
        .find(|id| !id.is_empty())
        .unwrap_or_default()
}

/// A 16-byte UUID, uppercase with hyphens.
pub fn uuid_upper(bytes: [u8; 16]) -> String {
    let hex: String = bytes.iter().map(|byte| format!("{byte:02X}")).collect();
    format!(
        "{}-{}-{}-{}-{}",
        &hex[..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..]
    )
}

#[cfg(target_os = "macos")]
use darwin::{boot_session_uuid as platform_boot_id, platform_uuid as platform_machine_id};

#[cfg(all(unix, not(target_os = "macos")))]
fn platform_machine_id() -> String {
    first_id_in(&LINUX_MACHINE_ID_FILES.map(Path::new))
}

/// `MachineGuid` of `HKLM\SOFTWARE\Microsoft\Cryptography`, as the server reads it.
#[cfg(windows)]
fn platform_machine_id() -> String {
    super::win::machine_guid()
}

#[cfg(target_os = "linux")]
fn platform_boot_id() -> String {
    first_id_in(&[Path::new("/proc/sys/kernel/random/boot_id")])
}

#[cfg(not(any(target_os = "macos", target_os = "linux")))]
fn platform_boot_id() -> String {
    String::new()
}

/// The host name, as Python's `socket.gethostname()` gives it.
pub fn host_name() -> String {
    #[cfg(unix)]
    {
        let mut buffer = [0u8; 256];
        // SAFETY: the buffer outlives the call, which writes at most its length.
        let failed = unsafe { libc::gethostname(buffer.as_mut_ptr().cast(), buffer.len()) } != 0;
        if failed {
            return String::new();
        }
        let end = buffer
            .iter()
            .position(|&byte| byte == 0)
            .unwrap_or(buffer.len());
        String::from_utf8_lossy(&buffer[..end]).into_owned()
    }
    #[cfg(windows)]
    {
        super::win::dns_host_name()
    }
}

#[cfg(target_os = "macos")]
mod darwin {
    /// `IOPlatformUUID` from `gethostuuid()`; never `kern.uuid`, which changes with OS updates.
    pub fn platform_uuid() -> String {
        let mut raw = [0u8; 16];
        let wait = libc::timespec {
            tv_sec: 5,
            tv_nsec: 0,
        };
        // SAFETY: `raw` holds the 16 bytes the call writes; `wait` outlives it.
        if unsafe { libc::gethostuuid(raw.as_mut_ptr(), &wait) } != 0 {
            return String::new();
        }
        super::uuid_upper(raw)
    }

    /// `kern.bootsessionuuid`.
    pub fn boot_session_uuid() -> String {
        let mut buffer = [0u8; 64];
        let mut size = buffer.len();
        // SAFETY: the name is NUL-terminated; the buffer and its size outlive the call.
        let failed = unsafe {
            libc::sysctlbyname(
                c"kern.bootsessionuuid".as_ptr(),
                buffer.as_mut_ptr().cast(),
                &mut size,
                std::ptr::null_mut(),
                0,
            )
        } != 0;
        if failed {
            return String::new();
        }
        let end = buffer[..size.min(buffer.len())]
            .iter()
            .position(|&byte| byte == 0)
            .unwrap_or(size.min(buffer.len()));
        String::from_utf8_lossy(&buffer[..end]).into_owned()
    }
}
