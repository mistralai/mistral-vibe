//! Test doubles for `Client`, with no app-server behind them.

use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, AtomicU8};
use std::sync::{Arc, Mutex};

use serde_json::Value;
use tokio::sync::mpsc;

use super::{Client, Notification, Pending};

impl Client {
    /// A `Client` whose writer and reader channels are immediately closed, so
    /// every `request` fails. Used only in tests that exercise pure reducer
    /// logic without a running app-server.
    #[doc(hidden)]
    pub fn stub() -> Self {
        let (to_writer, writer_rx) = mpsc::unbounded_channel::<Option<String>>();
        // Drop the writer receiver so `request` fails immediately.
        drop(writer_rx);
        Self::with_writer(to_writer, Pending::default())
    }

    /// A `Client` that answers every request with `null` and hands each written
    /// frame to the returned receiver, so a test can assert what reached the wire.
    #[doc(hidden)]
    pub fn stub_answering() -> (Self, mpsc::UnboundedReceiver<Value>) {
        Self::stub_recording(|_| true)
    }

    /// A `Client` that answers only `methods`, handing each written frame to the returned receiver.
    #[doc(hidden)]
    pub fn stub_answering_only(
        methods: &'static [&'static str],
    ) -> (Self, mpsc::UnboundedReceiver<Value>) {
        Self::stub_recording(|method| methods.contains(&method))
    }

    /// A `Client` that never answers, handing each written frame to the returned receiver.
    #[doc(hidden)]
    pub fn stub_silent() -> (Self, mpsc::UnboundedReceiver<Value>) {
        Self::stub_recording(|_| false)
    }

    /// A `Client` that answers each request using `responder`, handing written frames to the returned receiver.
    #[doc(hidden)]
    pub fn stub_with_responder<F>(mut responder: F) -> (Self, mpsc::UnboundedReceiver<Value>)
    where
        F: FnMut(&Value) -> Option<Result<Value, super::RequestFailure>> + Send + 'static,
    {
        let (to_writer, mut writer_rx) = mpsc::unbounded_channel::<Option<String>>();
        let (frames_tx, frames_rx) = mpsc::unbounded_channel();
        let pending = Pending::default();
        let answers = pending.clone();
        crate::work::spawn_daemon(async move {
            while let Some(Some(frame)) = writer_rx.recv().await {
                let Ok(frame) = serde_json::from_str::<Value>(&frame) else {
                    continue;
                };
                let id = frame.get("id").and_then(Value::as_u64);
                let response = responder(&frame);
                let _ = frames_tx.send(frame);
                if let Some(id) = id {
                    match response {
                        Some(res) => answers.deliver(id, res),
                        None => {
                            answers.remove(id);
                        }
                    }
                }
            }
        });
        (Self::with_writer(to_writer, pending), frames_rx)
    }

    /// A `Client` handing each written frame to the returned receiver, and answering with `null` the requests `answering` accepts.
    fn stub_recording(
        answering: impl Fn(&str) -> bool + Send + 'static,
    ) -> (Self, mpsc::UnboundedReceiver<Value>) {
        let (to_writer, mut writer_rx) = mpsc::unbounded_channel::<Option<String>>();
        let (frames_tx, frames_rx) = mpsc::unbounded_channel();
        let pending = Pending::default();
        let answers = pending.clone();
        crate::work::spawn_daemon(async move {
            while let Some(Some(frame)) = writer_rx.recv().await {
                let Ok(frame) = serde_json::from_str::<Value>(&frame) else {
                    continue;
                };
                let id = frame
                    .get("id")
                    .and_then(Value::as_u64)
                    .filter(|_| answering(frame["method"].as_str().unwrap_or_default()));
                let _ = frames_tx.send(frame);
                if let Some(id) = id {
                    answers.deliver(id, Ok(Value::Null));
                }
            }
        });
        (Self::with_writer(to_writer, pending), frames_rx)
    }

    fn with_writer(to_writer: mpsc::UnboundedSender<Option<String>>, pending: Pending) -> Self {
        let (notif_tx, _notif_rx) = mpsc::channel::<Notification>(1);
        Self {
            next_id: Arc::new(AtomicU64::new(1)),
            to_writer,
            pending,
            notif_tx,
            shutdown_requested: Arc::new(AtomicBool::new(false)),
            deny_callbacks: Arc::new(AtomicBool::new(false)),
            active_session: Arc::new(Mutex::new(None)),
            replay_drained: AtomicU64::new(0),
            server_pid: AtomicU32::new(0),
            cli_auth_mechanism: AtomicU8::new(0),
            shell_syntax: AtomicU8::new(0),
        }
    }
}
