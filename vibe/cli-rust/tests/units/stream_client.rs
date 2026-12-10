//! A client over a stream reaches a shared app-server and closes only its own side.

use std::future::Future;
use std::io;
use std::pin::Pin;
use std::task::{Context, Poll};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncRead, AsyncWrite, AsyncWriteExt, BufReader, ReadBuf};
use vibe_rs::server::{Client, RequestFailure, ServerHandle};

const DEADLINE: Duration = Duration::from_secs(5);

/// Await `future` within `DEADLINE`, naming what never came otherwise.
async fn within<F: Future>(what: &str, future: F) -> F::Output {
    tokio::time::timeout(DEADLINE, future)
        .await
        .unwrap_or_else(|_| panic!("{what} timed out"))
}

/// Answer each request with its method and a notification, until EOF or `hang_up_after` lines.
async fn serve<S>(stream: S, hang_up_after: Option<usize>) -> usize
where
    S: AsyncRead + AsyncWrite,
{
    let (read, mut write) = tokio::io::split(stream);
    let mut lines = BufReader::new(read).lines();
    let mut count = 0;
    while let Some(line) = lines.next_line().await.unwrap() {
        count += 1;
        let request: Value = serde_json::from_str(&line).unwrap();
        let notice = json!({"jsonrpc": "2.0", "method": "test/notified", "params": {}});
        let reply =
            json!({"jsonrpc": "2.0", "id": request["id"], "result": {"method": request["method"]}});
        write
            .write_all(format!("{notice}\n{reply}\n").as_bytes())
            .await
            .unwrap();
        if hang_up_after == Some(count) {
            break;
        }
    }
    count
}

/// One request round-trips, then the client's close reaches the server while the client lives.
async fn round_trip_then_close<C, S>(client_side: C, server_side: S)
where
    C: AsyncRead + AsyncWrite + Send + 'static,
    S: AsyncRead + AsyncWrite + Send + 'static,
{
    let server = tokio::spawn(serve(server_side, None));
    let (client, mut notifications, mut crash_rx) = Client::over_stream(client_side);

    let result = within("request", client.request("test/ping", json!({})))
        .await
        .expect("request failed");
    assert_eq!(result, json!({"method": "test/ping"}));
    let notified = within("notification", notifications.recv())
        .await
        .expect("notification");
    assert_eq!(notified.method, "test/notified");

    client.close_stdin().await;
    let lines = within("the server seeing the client's EOF", server)
        .await
        .unwrap();
    assert_eq!(lines, 1);
    within("the reader's end", crash_rx.changed())
        .await
        .unwrap();
    assert!(!*crash_rx.borrow(), "an expected close is not a crash");
    within(
        "leaving a shared server",
        ServerHandle::Shared.finish("test"),
    )
    .await;
}

#[tokio::test]
async fn a_client_over_a_duplex_stream_round_trips_and_closes() {
    let (client_side, server_side) = tokio::io::duplex(64 * 1024);
    round_trip_then_close(client_side, server_side).await;
}

/// A stream with no half-close, like a Windows named pipe: shutting it down only flushes.
struct NoHalfClose<S>(S);

impl<S: AsyncRead + Unpin> AsyncRead for NoHalfClose<S> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_read(cx, buf)
    }
}

impl<S: AsyncWrite + Unpin> AsyncWrite for NoHalfClose<S> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.0).poll_write(cx, buf)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_flush(cx)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_flush(cx)
    }
}

#[tokio::test]
async fn a_client_closes_a_stream_without_half_close_while_its_reader_waits() {
    let (client_side, server_side) = tokio::io::duplex(64 * 1024);
    round_trip_then_close(NoHalfClose(client_side), server_side).await;
}

#[cfg(unix)]
#[tokio::test]
async fn a_client_over_a_unix_socket_round_trips_and_closes() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("app-server.sock");
    let listener = tokio::net::UnixListener::bind(&path).unwrap();
    let (client_side, accepted) = within("connect", async {
        tokio::join!(tokio::net::UnixStream::connect(&path), listener.accept())
    })
    .await;
    round_trip_then_close(client_side.unwrap(), accepted.unwrap().0).await;
}

#[tokio::test]
async fn a_shared_server_hanging_up_is_a_crash() {
    let (client_side, server_side) = tokio::io::duplex(64 * 1024);
    let server = tokio::spawn(serve(server_side, Some(1)));
    let (client, _notifications, mut crash_rx) = Client::over_stream(client_side);
    within("request", client.request("test/ping", json!({})))
        .await
        .unwrap();
    within("the server's hang-up", server).await.unwrap();

    within("the reader's end", crash_rx.changed())
        .await
        .unwrap();
    assert!(
        *crash_rx.borrow(),
        "an unexpected hang-up surfaces as a crash"
    );
    let error = within(
        "request after the hang-up",
        client.request("test/ping", json!({})),
    )
    .await
    .unwrap_err();
    assert!(
        matches!(
            error.downcast_ref::<RequestFailure>(),
            Some(RequestFailure::AppServerClosed)
        ),
        "{error:#}"
    );
}
