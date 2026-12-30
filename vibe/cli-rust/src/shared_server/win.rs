//! The Win32 queries of the shared app server's client: the user's SID, elevation, the machine
//! id, the owner-only run directory, parent processes, and ending a stuck server
//! (`vibe stop --force`). The server side is P9a's
//! `_win_security.py`; these follow it.

use std::ffi::OsStr;
use std::io;
use std::os::windows::ffi::OsStrExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::path::Path;

use windows_sys::Win32::Foundation::{
    LocalFree, ERROR_SUCCESS, FILETIME, HANDLE, INVALID_HANDLE_VALUE,
};
use windows_sys::Win32::Security::Authorization::{
    ConvertSidToStringSidW, ConvertStringSecurityDescriptorToSecurityDescriptorW,
    GetNamedSecurityInfoW, SDDL_REVISION_1, SE_FILE_OBJECT,
};
use windows_sys::Win32::Security::{
    GetTokenInformation, TokenElevation, TokenStatistics, TokenUser, OWNER_SECURITY_INFORMATION,
    PSECURITY_DESCRIPTOR, PSID, SECURITY_ATTRIBUTES, TOKEN_ELEVATION, TOKEN_QUERY,
    TOKEN_STATISTICS, TOKEN_USER,
};
use windows_sys::Win32::Storage::FileSystem::CreateDirectoryW;
use windows_sys::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W, TH32CS_SNAPPROCESS,
};
use windows_sys::Win32::System::Registry::{
    RegGetValueW, HKEY_LOCAL_MACHINE, RRF_RT_REG_SZ, RRF_SUBKEY_WOW6464KEY,
};
use windows_sys::Win32::System::SystemInformation::{
    ComputerNamePhysicalDnsHostname, GetComputerNameExW,
};
use windows_sys::Win32::System::Threading::{
    GetCurrentProcess, GetProcessTimes, OpenProcess, OpenProcessToken, TerminateProcess,
    PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_TERMINATE,
};

/// Enough for TOKEN_USER: a SID is at most 68 bytes.
const TOKEN_USER_BYTES: usize = 512;

/// A NUL-terminated UTF-16 copy of `text`.
fn wide(text: &OsStr) -> Vec<u16> {
    text.encode_wide().chain(Some(0)).collect()
}

/// An owned handle, or the last error when `handle` is null or invalid.
fn owned(handle: HANDLE) -> io::Result<OwnedHandle> {
    if handle.is_null() || handle == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: a fresh handle this caller owns and nobody else closes.
    Ok(unsafe { OwnedHandle::from_raw_handle(handle) })
}

fn process_token(process: HANDLE) -> io::Result<OwnedHandle> {
    let mut token: HANDLE = std::ptr::null_mut();
    // SAFETY: `token` outlives the call, which writes one handle.
    if unsafe { OpenProcessToken(process, TOKEN_QUERY, &mut token) } == 0 {
        return Err(io::Error::last_os_error());
    }
    owned(token)
}

fn token_user_sid(token: &OwnedHandle) -> io::Result<String> {
    // usize-aligned, as TOKEN_USER holds a pointer.
    let mut buffer = vec![0usize; TOKEN_USER_BYTES / std::mem::size_of::<usize>()];
    let mut returned = 0u32;
    // SAFETY: the buffer is valid for the length given; Windows writes at most that much.
    let ok = unsafe {
        GetTokenInformation(
            token.as_raw_handle(),
            TokenUser,
            buffer.as_mut_ptr().cast(),
            TOKEN_USER_BYTES as u32,
            &mut returned,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the call filled a TOKEN_USER at the start of the aligned buffer.
    let user = unsafe { &*(buffer.as_ptr() as *const TOKEN_USER) };
    // SAFETY: the SID points into `buffer`, alive here.
    unsafe { sid_string(user.User.Sid) }
}

/// `sid` as text, such as `S-1-5-21-…-1001`.
///
/// # Safety
/// `sid` points to a valid SID for the duration of the call.
unsafe fn sid_string(sid: PSID) -> io::Result<String> {
    let mut text: *mut u16 = std::ptr::null_mut();
    // SAFETY: the caller keeps `sid` valid; Windows allocates `text`.
    if unsafe { ConvertSidToStringSidW(sid, &mut text) } == 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: a NUL-terminated string from LocalAlloc, freed right after the copy.
    let sid = unsafe {
        let len = (0..).take_while(|&i| *text.add(i) != 0).count();
        let sid = String::from_utf16_lossy(std::slice::from_raw_parts(text, len));
        LocalFree(text.cast());
        sid
    };
    Ok(sid)
}

/// The owner SID of the file at `path`. Every registration of the app-server registry is
/// created with the user as its owner (`_win_security.owner_only_file_sddl`).
pub fn file_owner_sid(path: &Path) -> io::Result<String> {
    let name = wide(path.as_os_str());
    let mut owner: PSID = std::ptr::null_mut();
    let mut descriptor: PSECURITY_DESCRIPTOR = std::ptr::null_mut();
    // SAFETY: `name` is NUL-terminated and outlives the call; Windows allocates `descriptor`,
    // which `owner` points into.
    let error = unsafe {
        GetNamedSecurityInfoW(
            name.as_ptr(),
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION,
            &mut owner,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            &mut descriptor,
        )
    };
    if error != ERROR_SUCCESS {
        return Err(io::Error::from_raw_os_error(error as i32));
    }
    // SAFETY: `owner` points into `descriptor`, freed only after the copy.
    let sid = unsafe { sid_string(owner) };
    // SAFETY: allocated by the call above, and no longer used.
    unsafe { LocalFree(descriptor.cast()) };
    sid
}

/// This process's user SID, such as `S-1-5-21-…-1001`.
pub fn current_user_sid() -> io::Result<String> {
    // SAFETY: the pseudo-handle of this process needs no closing.
    let token = process_token(unsafe { GetCurrentProcess() })?;
    token_user_sid(&token)
}

/// This process's logon session (its token's `AuthenticationId`), as the rendezvous key holds it
/// ([`super::key::logon_session_hex`]).
pub fn current_logon_session() -> io::Result<String> {
    // SAFETY: the pseudo-handle of this process needs no closing.
    let token = process_token(unsafe { GetCurrentProcess() })?;
    // SAFETY: TOKEN_STATISTICS is plain data, valid when zeroed.
    let mut statistics: TOKEN_STATISTICS = unsafe { std::mem::zeroed() };
    let mut returned = 0u32;
    // SAFETY: `statistics` is valid for its own size.
    let ok = unsafe {
        GetTokenInformation(
            token.as_raw_handle(),
            TokenStatistics,
            (&mut statistics as *mut TOKEN_STATISTICS).cast(),
            std::mem::size_of::<TOKEN_STATISTICS>() as u32,
            &mut returned,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    let session = statistics.AuthenticationId;
    Ok(super::key::logon_session_hex(
        session.HighPart,
        session.LowPart,
    ))
}

/// The user SID of process `pid`'s token.
pub fn process_user_sid(pid: u32) -> io::Result<String> {
    // SAFETY: plain call; the result is checked and owned.
    let process = owned(unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) })?;
    handle_user_sid(&process)
}

/// The user SID of the token of the process `process` is a handle to.
pub fn handle_user_sid(process: &OwnedHandle) -> io::Result<String> {
    let token = process_token(process.as_raw_handle())?;
    token_user_sid(&token)
}

/// Process `pid`, opened to end it (query and terminate rights). While this handle is open,
/// `pid` names this process and no other, even once it has exited.
pub fn open_to_terminate(pid: u32) -> io::Result<OwnedHandle> {
    // SAFETY: plain call; the result is checked and owned.
    owned(unsafe {
        OpenProcess(
            PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION,
            0,
            pid,
        )
    })
}

/// When the process `process` is a handle to started, in milliseconds since the Unix epoch.
pub fn creation_time_ms(process: &OwnedHandle) -> io::Result<i64> {
    let mut times = [FILETIME {
        dwLowDateTime: 0,
        dwHighDateTime: 0,
    }; 4];
    let [created, exited, kernel, user] = &mut times;
    // SAFETY: the four FILETIMEs outlive the call, which writes each once.
    if unsafe { GetProcessTimes(process.as_raw_handle(), created, exited, kernel, user) } == 0 {
        return Err(io::Error::last_os_error());
    }
    let ticks = (u64::from(created.dwHighDateTime) << 32) | u64::from(created.dwLowDateTime);
    Ok(super::terminate::filetime_to_unix_ms(ticks))
}

/// End the process `process` is a handle to, with exit code `code`. It ends asynchronously.
pub fn terminate_process(process: &OwnedHandle, code: u32) -> io::Result<()> {
    // SAFETY: the handle is open and has PROCESS_TERMINATE.
    if unsafe { TerminateProcess(process.as_raw_handle(), code) } == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// Whether this process runs with an elevated (administrator) token.
pub fn token_is_elevated() -> io::Result<bool> {
    // SAFETY: the pseudo-handle of this process needs no closing.
    let token = process_token(unsafe { GetCurrentProcess() })?;
    let mut elevation = TOKEN_ELEVATION { TokenIsElevated: 0 };
    let mut returned = 0u32;
    // Exactly sizeof(TOKEN_ELEVATION): a larger buffer fails with ERROR_BAD_LENGTH.
    // SAFETY: `elevation` is valid for its own size.
    let ok = unsafe {
        GetTokenInformation(
            token.as_raw_handle(),
            TokenElevation,
            (&mut elevation as *mut TOKEN_ELEVATION).cast(),
            std::mem::size_of::<TOKEN_ELEVATION>() as u32,
            &mut returned,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(elevation.TokenIsElevated != 0)
}

/// Whether this process is in a job that refuses `CREATE_BREAKAWAY_FROM_JOB` (D16).
pub fn job_refuses_breakaway() -> io::Result<bool> {
    use windows_sys::Win32::System::JobObjects::{
        IsProcessInJob, JobObjectExtendedLimitInformation, QueryInformationJobObject,
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_BREAKAWAY_OK,
    };

    let mut in_job = 0;
    // SAFETY: the pseudo-handle needs no closing; `in_job` outlives the call.
    if unsafe { IsProcessInJob(GetCurrentProcess(), std::ptr::null_mut(), &mut in_job) } == 0 {
        return Err(io::Error::last_os_error());
    }
    if in_job == 0 {
        return Ok(false);
    }
    let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
    // SAFETY: `limits` is valid for its own size; a null job is this process's job.
    let ok = unsafe {
        QueryInformationJobObject(
            std::ptr::null_mut(),
            JobObjectExtendedLimitInformation,
            (&mut limits as *mut JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            std::ptr::null_mut(),
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    // `CREATE_BREAKAWAY_FROM_JOB` needs `JOB_OBJECT_LIMIT_BREAKAWAY_OK`; a job with only
    // `SILENT_BREAKAWAY_OK` detaches children started without the flag, not with it.
    Ok(limits.BasicLimitInformation.LimitFlags & JOB_OBJECT_LIMIT_BREAKAWAY_OK == 0)
}

/// `MachineGuid` of `HKLM\SOFTWARE\Microsoft\Cryptography`, trimmed, case kept; empty when it
/// cannot be read. The 64-bit view, as the 64-bit Python server reads it.
pub fn machine_guid() -> String {
    let subkey = wide(OsStr::new(r"SOFTWARE\Microsoft\Cryptography"));
    let value = wide(OsStr::new("MachineGuid"));
    let mut data = [0u16; 128];
    let mut size = std::mem::size_of_val(&data) as u32;
    // SAFETY: the strings are NUL-terminated; `data` is valid for `size` bytes.
    let status = unsafe {
        RegGetValueW(
            HKEY_LOCAL_MACHINE,
            subkey.as_ptr(),
            value.as_ptr(),
            RRF_RT_REG_SZ | RRF_SUBKEY_WOW6464KEY,
            std::ptr::null_mut(),
            data.as_mut_ptr().cast(),
            &mut size,
        )
    };
    if status != ERROR_SUCCESS {
        return String::new();
    }
    let units = (size as usize / 2).min(data.len());
    let end = data[..units]
        .iter()
        .position(|&unit| unit == 0)
        .unwrap_or(units);
    String::from_utf16_lossy(&data[..end]).trim().to_owned()
}

/// The host name as Python's `socket.gethostname()` gives it on Windows: the DNS host name,
/// not `COMPUTERNAME` (NetBIOS, uppercase, cut at 15 characters).
pub fn dns_host_name() -> String {
    let mut buffer = [0u16; 256];
    let mut size = buffer.len() as u32;
    // SAFETY: `buffer` holds `size` UTF-16 units.
    let ok = unsafe {
        GetComputerNameExW(
            ComputerNamePhysicalDnsHostname,
            buffer.as_mut_ptr(),
            &mut size,
        )
    };
    if ok == 0 {
        return std::env::var("COMPUTERNAME").unwrap_or_default();
    }
    String::from_utf16_lossy(&buffer[..(size as usize).min(buffer.len())])
}

/// Create `path` with `sddl` as its security descriptor. `AlreadyExists` when it exists: an
/// existing directory is the server's to check.
pub fn create_directory(path: &Path, sddl: &str) -> io::Result<()> {
    let text = wide(OsStr::new(sddl));
    let mut descriptor: PSECURITY_DESCRIPTOR = std::ptr::null_mut();
    // SAFETY: `text` is NUL-terminated; Windows allocates `descriptor`, freed below.
    let ok = unsafe {
        ConvertStringSecurityDescriptorToSecurityDescriptorW(
            text.as_ptr(),
            SDDL_REVISION_1,
            &mut descriptor,
            std::ptr::null_mut(),
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    let attributes = SECURITY_ATTRIBUTES {
        nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
        lpSecurityDescriptor: descriptor,
        bInheritHandle: 0,
    };
    let path = wide(path.as_os_str());
    // SAFETY: `path` is NUL-terminated and `attributes` points at a live descriptor.
    let created = unsafe { CreateDirectoryW(path.as_ptr(), &attributes) };
    let error = io::Error::last_os_error();
    // SAFETY: allocated by the conversion above, used no more.
    unsafe { LocalFree(descriptor) };
    if created == 0 {
        return Err(error);
    }
    Ok(())
}

/// The parent pid of process `pid`, from a process snapshot.
pub fn parent_pid(pid: u32) -> Option<u32> {
    // SAFETY: plain call; the result is checked and owned.
    let snapshot = owned(unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) }).ok()?;
    let mut entry = PROCESSENTRY32W {
        dwSize: std::mem::size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    // SAFETY: `entry` is valid and its size set, as the snapshot API requires.
    let mut more = unsafe { Process32FirstW(snapshot.as_raw_handle(), &mut entry) } != 0;
    while more {
        if entry.th32ProcessID == pid {
            return Some(entry.th32ParentProcessID);
        }
        // SAFETY: as above.
        more = unsafe { Process32NextW(snapshot.as_raw_handle(), &mut entry) } != 0;
    }
    None
}
