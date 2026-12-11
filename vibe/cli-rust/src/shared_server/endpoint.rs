//! Where a shared app server listens, on each OS, and how a client reaches it, checked, before it
//! sends anything ("Endpoint" and "Hello v1" in the contract).
//!
//! `vibe status` and `vibe stop` reach a server through [`ask`], whatever the OS.

use std::path::{Path, PathBuf};
use std::time::Duration;

use serde::Deserialize;
use tokio::io::{AsyncRead, AsyncWrite};

use super::hello::{self, HelloAnswer, HelloFailure, HelloRequest, HELLO_TIMEOUT};

/// Where one rendezvous key's server is found.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SharedEndpoint {
    /// macOS and Linux: `<run dir>/<key>.sock`.
    Socket(PathBuf),
    /// Windows: `$VIBE_HOME\active\shared-app-server\<key>.json`, which names the pipe.
    Published(PathBuf),
}

impl SharedEndpoint {
    /// The file that stands for the endpoint: the socket, or the published name.
    pub fn path(&self) -> &Path {
        match self {
            Self::Socket(path) | Self::Published(path) => path,
        }
    }
}

/// A connection to a shared server, whatever carries it.
pub trait SharedIo: AsyncRead + AsyncWrite + Unpin + Send {}

impl<T: AsyncRead + AsyncWrite + Unpin + Send> SharedIo for T {}

pub type SharedStream = Box<dyn SharedIo>;

/// The folder, under `VIBE_HOME`, where a Windows server publishes its pipe's name.
pub const PUBLISHED_DIR: [&str; 2] = ["active", "shared-app-server"];

/// `$VIBE_HOME\active\shared-app-server\<key>.json`.
pub fn published_path(vibe_home: &Path, key: &str) -> PathBuf {
    let mut path = vibe_home.to_path_buf();
    path.extend(PUBLISHED_DIR);
    path.join(format!("{key}.json"))
}

/// What a Windows server publishes. Readers ignore unknown fields.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct PublishedPipe {
    pub pipe: String,
    /// The serving process, which may not be the one the CLI started (a launcher sits between).
    pub pid: u32,
}

/// How many hex digits end a pipe's name: 128 random bits.
const PIPE_RANDOM_HEX: usize = 32;

/// Whether `pipe` is exactly a name the server gives for `user_sid` and `key`:
/// `\\.\pipe\vibe-<user SID>-<key>-` and 32 lowercase hex digits. Never a pipe of another host,
/// which opening would authenticate this user to over the network before any check could run.
pub fn is_local_pipe_name(pipe: &str, user_sid: &str, key: &str) -> bool {
    let prefix = format!(r"\\.\pipe\vibe-{user_sid}-{key}-");
    pipe.strip_prefix(&prefix).is_some_and(|random| {
        random.len() == PIPE_RANDOM_HEX
            && random
                .bytes()
                .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
    })
}

/// How many hex digits a rendezvous key has.
const KEY_HEX: usize = 16;

/// The rendezvous key of `pipe` when it is a local name the server gives for `user_sid`, whatever
/// the key ([`is_local_pipe_name`]); `None` otherwise. For a pipe a registration names, read
/// across builds by `vibe status` and `vibe stop`.
pub fn registered_pipe_key<'a>(pipe: &'a str, user_sid: &str) -> Option<&'a str> {
    let rest = pipe.strip_prefix(&format!(r"\\.\pipe\vibe-{user_sid}-"))?;
    let key = rest.get(..KEY_HEX)?;
    (key.bytes()
        .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        && is_local_pipe_name(pipe, user_sid, key))
    .then_some(key)
}

/// The published name, or `None` when the content is not a valid publication, as the server
/// reads it: a JSON object with a `pipe` that is a local name of `user_sid` and `key`
/// ([`is_local_pipe_name`]), and a positive `pid`.
pub fn parse_published(content: &[u8], user_sid: &str, key: &str) -> Option<PublishedPipe> {
    let value: serde_json::Value = serde_json::from_slice(content).ok()?;
    if !value.is_object() {
        return None;
    }
    let published: PublishedPipe = serde_json::from_value(value).ok()?;
    (published.pid > 0 && is_local_pipe_name(&published.pipe, user_sid, key)).then_some(published)
}

/// Connect to `endpoint`, and check that its server is this user's own before anything is sent:
/// the socket peer's uid on POSIX; on Windows, that the pipe's server process is the published
/// one and runs as this user's SID.
pub async fn connect_checked(endpoint: &SharedEndpoint) -> Result<SharedStream, HelloFailure> {
    connect_checked_within(endpoint, HELLO_TIMEOUT).await
}

/// [`connect_checked`], waiting up to `wait` for a free instance of a Windows pipe whose
/// instances are all busy ([`HelloFailure::Busy`] after that). A socket connects or fails at once.
pub async fn connect_checked_within(
    endpoint: &SharedEndpoint,
    wait: Duration,
) -> Result<SharedStream, HelloFailure> {
    #[cfg(unix)]
    let _ = wait;
    match endpoint {
        #[cfg(unix)]
        SharedEndpoint::Socket(socket) => Ok(Box::new(hello::connect_checked(socket).await?)),
        #[cfg(windows)]
        SharedEndpoint::Published(published) => Ok(Box::new(
            super::pipe::connect_checked(published, wait).await?,
        )),
        #[allow(unreachable_patterns)]
        _ => Err(HelloFailure::Io(std::io::Error::new(
            std::io::ErrorKind::Unsupported,
            "this OS has no such endpoint",
        ))),
    }
}

/// Ask the server at `endpoint` once, for a `status` or `stop`, after which it closes the
/// connection.
pub async fn ask(
    endpoint: &SharedEndpoint,
    request: &HelloRequest,
) -> Result<HelloAnswer, HelloFailure> {
    let stream = connect_checked(endpoint).await?;
    hello::say_hello(stream, request)
        .await
        .map(|(answer, _)| answer)
}

/// Ask the server a registration names, at its `endpoint` (the socket, or on Windows the pipe)
/// and with its `pid`, once, with the same checks as [`connect_checked`]: `vibe status` and
/// `vibe stop` reach every build's server this way.
pub async fn ask_registered(
    endpoint: &Path,
    pid: u32,
    request: &HelloRequest,
) -> Result<HelloAnswer, HelloFailure> {
    #[cfg(unix)]
    {
        let _ = pid;
        hello::ask(endpoint, request).await
    }
    #[cfg(windows)]
    {
        let stream = super::pipe::connect_registered(&endpoint.to_string_lossy(), pid).await?;
        hello::say_hello(stream, request)
            .await
            .map(|(answer, _)| answer)
    }
}

/// Python's non-strict `os.path.realpath` on Windows, given `final_path` (`canonicalize` there):
/// the longest ancestor of `absolute` that resolves, without its `\\?\` prefix, then the rest as
/// given. So a Vibe home that does not exist yet keys as the server keys it, even when an existing
/// parent is spelled with another case or goes through a junction.
pub fn realpath_nonstrict(
    absolute: &Path,
    final_path: impl Fn(&Path) -> std::io::Result<PathBuf>,
) -> PathBuf {
    let mut tail = Vec::new();
    let mut current = absolute;
    loop {
        if let Ok(real) = final_path(current) {
            let mut resolved = PathBuf::from(strip_verbatim(&real.to_string_lossy()));
            resolved.extend(tail.iter().rev());
            return resolved;
        }
        match (current.parent(), current.file_name()) {
            (Some(parent), Some(name)) => {
                tail.push(name);
                current = parent;
            }
            _ => return absolute.to_path_buf(),
        }
    }
}

/// `canonicalize`'s answer on Windows without its `\\?\` prefix, as Python's `os.path.realpath`
/// gives it: `\\?\C:\x` is `C:\x` and `\\?\UNC\host\share` is `\\host\share`.
pub fn strip_verbatim(path: &str) -> String {
    if let Some(rest) = path.strip_prefix(r"\\?\UNC\") {
        return format!(r"\\{rest}");
    }
    path.strip_prefix(r"\\?\").unwrap_or(path).to_owned()
}

/// P9a's owner-only directory descriptor, in SDDL: only the user and SYSTEM, the user as owner.
pub fn owner_only_dir_sddl(user_sid: &str) -> String {
    format!("O:{user_sid}D:P(A;OICI;FA;;;{user_sid})(A;OICI;FA;;;SY)")
}

/// Why the pipe's server is not this user's published server; `None` when it is. Another
/// process of the user could create an instance of the published name once the server's are
/// busy, so the pid must be the published one; and its token must be this user's.
pub fn server_problem(
    server_pid: u32,
    server_sid: &str,
    published_pid: u32,
    own_sid: &str,
) -> Option<String> {
    if server_pid != published_pid {
        return Some(format!(
            "the pipe is served by pid {server_pid}, not by the published pid {published_pid}"
        ));
    }
    if server_sid != own_sid {
        return Some(format!("the pipe's server runs as {server_sid}"));
    }
    None
}
