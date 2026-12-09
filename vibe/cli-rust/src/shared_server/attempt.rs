//! One connect attempt: reach the socket, check its owner, and exchange the `connect` hello.

use std::path::Path;
use std::time::Duration;

use tokio::io::BufReader;
use tokio::net::UnixStream;

use super::hello::{self, HelloAnswer, HelloFailure, HelloRequest, Intent};

/// What one attempt found at the socket.
pub enum Attempt {
    /// `ok`: JSON-RPC follows on this stream, starting with `initialize`.
    Accepted {
        stream: BufReader<UnixStream>,
        /// The server's pid, as its answer gives it.
        pid: Option<u32>,
    },
    /// No socket, or nothing listening on it.
    NoServer,
    /// The connection ended before an answer: a draining server closes queued connections.
    Closed,
    /// A hello error (`build_mismatch`, `bad_hello`, or the `not_allowed` reason).
    Refused(String),
    /// The socket's peer runs as another user: nothing was sent.
    WrongOwner,
    /// No answer within the wait.
    NoAnswer,
}

/// Connect, check the peer uid before sending anything, then send the `connect` hello and
/// wait up to `wait` for its answer.
pub async fn connect(socket: &Path, build: &str, wait: Duration) -> Attempt {
    let stream = match hello::connect_checked(socket).await {
        Ok(stream) => stream,
        Err(HelloFailure::OtherUser(_)) => return Attempt::WrongOwner,
        Err(HelloFailure::TimedOut) => return Attempt::NoAnswer,
        Err(_) => return Attempt::NoServer,
    };
    let request = HelloRequest::new(Intent::Connect, build);
    match hello::say_hello_within(stream, &request, wait).await {
        Ok((answer, stream)) => match refusal(&answer) {
            None => Attempt::Accepted {
                stream,
                pid: answer.pid,
            },
            Some(error) => Attempt::Refused(error),
        },
        Err(HelloFailure::TimedOut) => Attempt::NoAnswer,
        Err(HelloFailure::OtherUser(_)) => Attempt::WrongOwner,
        Err(HelloFailure::Invalid(_)) => Attempt::Refused("bad_hello".into()),
        Err(HelloFailure::Closed | HelloFailure::Io(_)) => Attempt::Closed,
    }
}

/// `None` for `ok: true`; otherwise the error code, or the `not_allowed` reason.
pub fn refusal(answer: &HelloAnswer) -> Option<String> {
    if answer.ok {
        return None;
    }
    Some(match (answer.error.as_deref(), answer.reason.as_deref()) {
        (Some("not_allowed"), Some(reason)) => reason.to_owned(),
        (Some(error), _) => error.to_owned(),
        (None, _) => "bad_hello".into(),
    })
}

/// The hello `status` answer, which any build gives; `None` when there is none.
pub async fn status(socket: &Path, build: &str) -> Option<HelloAnswer> {
    let answer = hello::ask(socket, &HelloRequest::new(Intent::Status, build))
        .await
        .ok()?;
    answer.ok.then_some(answer)
}
