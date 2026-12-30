//! One connect attempt: reach the endpoint, check its server, and exchange the `connect` hello.

use std::time::Duration;

use tokio::io::BufReader;

use super::endpoint::{self, SharedEndpoint, SharedStream};
use super::hello::{self, HelloAnswer, HelloFailure, HelloRequest, Intent, HELLO_TIMEOUT};

#[cfg(test)]
mod tests;

/// What one attempt found at the endpoint.
pub enum Attempt {
    /// `ok`: JSON-RPC follows on this stream, starting with `initialize`.
    Accepted {
        stream: BufReader<SharedStream>,
        /// The server's pid, as its answer gives it.
        pid: Option<u32>,
    },
    /// No socket or published pipe, or nothing listening on it.
    NoServer,
    /// The connection ended before an answer: a draining server closes queued connections.
    Closed,
    /// A hello error (`build_mismatch`, `bad_hello`, `overloaded`, `check_failed`,
    /// `check_timed_out`, or the `not_allowed` reason).
    Refused(String),
    /// The endpoint's server runs as another user, or is not the published one: nothing was sent.
    WrongOwner,
    /// No answer within the wait.
    NoAnswer,
}

/// Connect, check the server before sending anything, then send the `connect` hello and
/// wait for its answer, all within `wait`: a Windows pipe with no free instance is waited for
/// out of the same `wait`, so an attempt never overruns the election's deadline.
pub async fn connect(endpoint: &SharedEndpoint, build: &str, wait: Duration) -> Attempt {
    let deadline = crate::clock::real_now() + wait;
    let stream = match endpoint::connect_checked_within(endpoint, wait.min(HELLO_TIMEOUT)).await {
        Ok(stream) => stream,
        Err(failure) => return unreached(&failure),
    };
    let left = deadline.saturating_duration_since(crate::clock::real_now());
    let request = HelloRequest::new(Intent::Connect, build);
    match hello::say_hello_within(stream, &request, left).await {
        Ok((answer, stream)) => match refusal(&answer) {
            None => Attempt::Accepted {
                stream,
                pid: answer.pid,
            },
            Some(error) => Attempt::Refused(error),
        },
        Err(HelloFailure::TimedOut | HelloFailure::Busy) => Attempt::NoAnswer,
        Err(HelloFailure::OtherUser(_) | HelloFailure::NotOurServer(_)) => Attempt::WrongOwner,
        Err(HelloFailure::Invalid(_)) => Attempt::Refused("bad_hello".into()),
        Err(HelloFailure::Closed | HelloFailure::Io(_)) => Attempt::Closed,
    }
}

/// What a failed connect means for the election. A pipe that stays busy is a server that takes
/// no connection, so it is not answering: the CLI falls back to private rather than starting a
/// contender that would only lose to it. (`vibe stop` reads it as closed and waits for it to
/// exit.)
fn unreached(failure: &HelloFailure) -> Attempt {
    match failure {
        HelloFailure::OtherUser(_) | HelloFailure::NotOurServer(_) => Attempt::WrongOwner,
        HelloFailure::TimedOut | HelloFailure::Busy => Attempt::NoAnswer,
        HelloFailure::Io(_) | HelloFailure::Closed | HelloFailure::Invalid(_) => Attempt::NoServer,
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
pub async fn status(endpoint: &SharedEndpoint, build: &str) -> Option<HelloAnswer> {
    let answer = endpoint::ask(endpoint, &HelloRequest::new(Intent::Status, build))
        .await
        .ok()?;
    answer.ok.then_some(answer)
}
