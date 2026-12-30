//! Hello v1: the one line each way that opens every connection to a shared app server (ADR 0023).

use std::time::Duration;

use serde::{Deserialize, Serialize};
use tokio::io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader};

pub const HELLO_VERSION: u32 = 1;
/// How long a client waits for the server's answer before it treats the server as not answering.
/// The protocol reference asks for longer than the server's access checks plus its session
/// reads: 5 s before the hello, 5 s for the intent, each with the 0.1 s the server gives a late
/// answer, then about 2 s to read the sessions. The client sends its hello as it connects, so the
/// server's 5 s for reading it never adds up. That is 12.2 s at worst, so the client waits 2.8 s
/// more.
pub const HELLO_TIMEOUT: Duration = Duration::from_secs(15);
/// The longest answer line read: a `status` lists every open session.
const MAX_ANSWER_BYTES: u64 = 8 * 1024 * 1024;
/// The hello error of a server with too many peers to check at once. It says nothing about the
/// peer: the same hello may get through a moment later.
pub const OVERLOADED: &str = "overloaded";
/// The hello error of a server whose access check failed, a bug in the server. It says nothing
/// about the peer, and its log says why.
pub const CHECK_FAILED: &str = "check_failed";
/// The hello error of a server whose access check itself did not end in time, as when an OS read
/// hangs. It says nothing about the peer either.
pub const CHECK_TIMED_OUT: &str = "check_timed_out";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Intent {
    Connect,
    Status,
    Stop,
}

/// The client's first line. `build` may be empty for `status` and `stop`, which any build answers.
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct HelloRequest {
    pub vibe_hello: u32,
    pub build: String,
    pub intent: Intent,
    pub client_pid: u32,
    /// `stop` only: stop even while a session is in a turn.
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub force: bool,
}

impl HelloRequest {
    pub fn new(intent: Intent, build: impl Into<String>) -> Self {
        Self {
            vibe_hello: HELLO_VERSION,
            build: build.into(),
            intent,
            client_pid: std::process::id(),
            force: false,
        }
    }

    pub fn line(&self) -> String {
        let mut line = serde_json::to_string(self).expect("a hello serializes");
        line.push('\n');
        line
    }
}

/// A session open in the server, as `status` and `stop` list it.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct SharedSession {
    pub id: String,
    #[serde(default)]
    pub title: Option<String>,
    #[serde(default)]
    pub cwd: Option<String>,
    /// Values are only ever added: show one this build does not know as is.
    pub state: String,
    #[serde(default)]
    pub held: bool,
}

/// The server's one-line answer. Fields are only ever added; unknown ones are ignored.
#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HelloAnswer {
    pub vibe_hello: u32,
    pub ok: bool,
    /// `bad_hello`, `build_mismatch`, `not_allowed`, `overloaded`, `check_failed`,
    /// `check_timed_out`, `busy`, or a later one.
    #[serde(default)]
    pub error: Option<String>,
    /// Why `not_allowed`.
    #[serde(default)]
    pub reason: Option<String>,
    /// Why `bad_hello`.
    #[serde(default)]
    pub message: Option<String>,
    #[serde(default)]
    pub build: Option<String>,
    #[serde(default)]
    pub pid: Option<u32>,
    /// Milliseconds since the Unix epoch.
    #[serde(default)]
    pub started_at: Option<i64>,
    #[serde(default)]
    pub clients: Option<u64>,
    #[serde(default)]
    pub sessions: Vec<SharedSession>,
    #[serde(default)]
    pub stopping: bool,
    /// `status` only: why the server no longer takes connections (`install_changed` after an
    /// update, or a later reason); absent while it does.
    #[serde(default)]
    pub draining: Option<String>,
}

/// Why no answer came: the server is not answering.
#[derive(Debug)]
pub enum HelloFailure {
    Io(std::io::Error),
    /// The endpoint is served by another user's process.
    OtherUser(u32),
    /// Windows: the pipe's server is not the published one, or runs as another user.
    NotOurServer(String),
    TimedOut,
    /// Windows: every instance of the pipe stayed busy for the whole wait, so no connection was
    /// made: a draining server whose connected clients keep the name alive, or a stuck one.
    Busy,
    /// The server closed the connection without answering.
    Closed,
    Invalid(String),
}

impl std::fmt::Display for HelloFailure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Io(error) => write!(f, "{error}"),
            Self::OtherUser(uid) => write!(f, "the endpoint belongs to uid {uid}"),
            Self::NotOurServer(problem) => write!(f, "{problem}"),
            Self::TimedOut => write!(f, "no answer within {}s", HELLO_TIMEOUT.as_secs()),
            Self::Busy => write!(
                f,
                "every instance of its pipe stayed busy: it takes no connection"
            ),
            Self::Closed => write!(f, "closed without answering"),
            Self::Invalid(why) => write!(f, "an answer that is not hello v1: {why}"),
        }
    }
}

impl std::error::Error for HelloFailure {}

/// Send `request` on a stream already checked to reach the user's own server, and read the
/// answer line. The returned reader keeps any byte read past it, for the JSON-RPC of a `connect`.
pub async fn say_hello<S>(
    stream: S,
    request: &HelloRequest,
) -> Result<(HelloAnswer, BufReader<S>), HelloFailure>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    say_hello_within(stream, request, HELLO_TIMEOUT).await
}

/// [`say_hello`], waiting up to `wait` for the answer: a server still starting answers late.
pub async fn say_hello_within<S>(
    stream: S,
    request: &HelloRequest,
    wait: Duration,
) -> Result<(HelloAnswer, BufReader<S>), HelloFailure>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    let mut stream = BufReader::new(stream);
    let exchange = async {
        stream
            .get_mut()
            .write_all(request.line().as_bytes())
            .await?;
        stream.get_mut().flush().await?;
        let mut line = Vec::new();
        (&mut stream)
            .take(MAX_ANSWER_BYTES)
            .read_until(b'\n', &mut line)
            .await?;
        Ok::<_, std::io::Error>(line)
    };
    let line = tokio::time::timeout(wait, exchange)
        .await
        .map_err(|_| HelloFailure::TimedOut)?
        .map_err(HelloFailure::Io)?;
    Ok((parse_answer(&line)?, stream))
}

/// The server's answer line.
pub fn parse_answer(line: &[u8]) -> Result<HelloAnswer, HelloFailure> {
    if line.is_empty() {
        return Err(HelloFailure::Closed);
    }
    if !line.ends_with(b"\n") {
        return Err(HelloFailure::Invalid("no end of line".into()));
    }
    serde_json::from_slice(line).map_err(|error| HelloFailure::Invalid(error.to_string()))
}

/// Connect to the Unix socket at `endpoint`, and check that its server runs as this user
/// before anything is sent.
#[cfg(unix)]
pub async fn connect_checked(
    endpoint: &std::path::Path,
) -> Result<tokio::net::UnixStream, HelloFailure> {
    let connect = tokio::net::UnixStream::connect(endpoint);
    let stream = tokio::time::timeout(HELLO_TIMEOUT, connect)
        .await
        .map_err(|_| HelloFailure::TimedOut)?
        .map_err(HelloFailure::Io)?;
    let peer = stream.peer_cred().map_err(HelloFailure::Io)?.uid();
    // SAFETY: geteuid has no preconditions.
    let own = unsafe { libc::geteuid() };
    if peer != own {
        return Err(HelloFailure::OtherUser(peer));
    }
    Ok(stream)
}

/// Ask the server at `endpoint` once, for a `status` or `stop`, after which it closes the connection.
#[cfg(unix)]
pub async fn ask(
    endpoint: &std::path::Path,
    request: &HelloRequest,
) -> Result<HelloAnswer, HelloFailure> {
    let stream = connect_checked(endpoint).await?;
    say_hello(stream, request).await.map(|(answer, _)| answer)
}
