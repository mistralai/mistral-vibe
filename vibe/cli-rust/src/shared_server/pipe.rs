//! Windows: reach the shared server through the pipe its published file names, and check that
//! server before anything is sent.

use std::io;
use std::os::windows::io::AsRawHandle;
use std::path::Path;
use std::time::Duration;

use tokio::net::windows::named_pipe::{ClientOptions, NamedPipeClient};
use windows_sys::Win32::Foundation::ERROR_PIPE_BUSY;
use windows_sys::Win32::Storage::FileSystem::SECURITY_IDENTIFICATION;
use windows_sys::Win32::System::Pipes::GetNamedPipeServerProcessId;

use super::endpoint::{parse_published, registered_pipe_key, server_problem};
use super::hello::{HelloFailure, HELLO_TIMEOUT};
use super::win;

/// How often a client retries a pipe whose instances are all busy.
const BUSY_RETRY: Duration = Duration::from_millis(50);

/// Read the published name, open that pipe, and check its server. A missing, unreadable or
/// invalid publication is an I/O error: no server yet.
pub async fn connect_checked(
    published: &Path,
    wait: Duration,
) -> Result<NamedPipeClient, HelloFailure> {
    // A few bytes on a local disk; the crate builds tokio without its `fs` feature.
    let content = std::fs::read(published).map_err(HelloFailure::Io)?;
    let own = win::current_user_sid().map_err(HelloFailure::Io)?;
    // The file is `<key>.json`.
    let key = published
        .file_stem()
        .and_then(|stem| stem.to_str())
        .unwrap_or_default();
    let target = parse_published(&content, &own, key).ok_or_else(|| {
        HelloFailure::Io(io::Error::new(
            io::ErrorKind::InvalidData,
            "not a valid publication",
        ))
    })?;
    open_checked(&target.pipe, target.pid, &own, wait).await
}

/// Open the pipe a shared server's registration names, whatever its build, and check its server
/// as [`connect_checked`] does. A name that is not a local pipe of this user's (another host's,
/// whose opening would authenticate this user to it) is refused before it is opened.
pub async fn connect_registered(pipe: &str, pid: u32) -> Result<NamedPipeClient, HelloFailure> {
    let own = win::current_user_sid().map_err(HelloFailure::Io)?;
    if pid == 0 || registered_pipe_key(pipe, &own).is_none() {
        return Err(HelloFailure::NotOurServer(format!(
            "its registration names {pipe:?}, not a local pipe of this user"
        )));
    }
    open_checked(pipe, pid, &own, HELLO_TIMEOUT).await
}

/// Open `pipe`, waiting up to `wait` for a free instance, and check that its server process is
/// `pid` and runs as `own` before anything is sent.
async fn open_checked(
    pipe: &str,
    pid: u32,
    own: &str,
    wait: Duration,
) -> Result<NamedPipeClient, HelloFailure> {
    let client = open(pipe, wait).await?;
    let mut server_pid = 0u32;
    // SAFETY: the client's handle is open for the call, which writes one u32.
    if unsafe { GetNamedPipeServerProcessId(client.as_raw_handle(), &mut server_pid) } == 0 {
        return Err(HelloFailure::Io(io::Error::last_os_error()));
    }
    // A server whose user cannot be read is not trusted.
    let server = win::process_user_sid(server_pid)
        .map_err(|error| HelloFailure::NotOurServer(format!("its user cannot be read: {error}")))?;
    match server_problem(server_pid, &server, pid, own) {
        Some(problem) => Err(HelloFailure::NotOurServer(problem)),
        None => Ok(client),
    }
}

/// Open the pipe for identification only, so its server cannot impersonate this CLI; retry
/// while every instance is busy, for up to `wait`. A server serving its clients always has a
/// free instance soon; one whose instances stay busy that long takes no connection
/// ([`HelloFailure::Busy`]), as a draining server whose connected clients keep the name alive.
async fn open(pipe: &str, wait: Duration) -> Result<NamedPipeClient, HelloFailure> {
    let deadline = crate::clock::real_now() + wait;
    loop {
        // `security_qos_flags` adds SECURITY_SQOS_PRESENT.
        match ClientOptions::new()
            .security_qos_flags(SECURITY_IDENTIFICATION)
            .open(pipe)
        {
            Err(error) if error.raw_os_error() == Some(ERROR_PIPE_BUSY as i32) => {
                if crate::clock::real_now() >= deadline {
                    return Err(HelloFailure::Busy);
                }
                crate::clock::sleep_real(BUSY_RETRY).await;
            }
            opened => return opened.map_err(HelloFailure::Io),
        }
    }
}
