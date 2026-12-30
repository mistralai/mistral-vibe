//! Requests awaiting a response; closed for good once the app-server is gone.

use std::collections::HashMap;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Instant;

use serde_json::Value;
use tokio::sync::oneshot;

use super::process::RequestFailure;

type Reply = Result<Value, RequestFailure>;
type TrackedReply = (Reply, crate::work::Work);

enum Waiter {
    Plain(oneshot::Sender<Reply>),
    Tracked(oneshot::Sender<TrackedReply>),
}

impl Waiter {
    fn send(self, reply: Reply) {
        match self {
            Self::Plain(tx) => {
                let _ = tx.send(reply);
            }
            Self::Tracked(tx) => {
                let _ = tx.send((reply, crate::work::Work::start()));
            }
        }
    }
}

type Waiters = Option<HashMap<u64, Waiter>>;

/// `None` once closed: a request can never wait on an app-server that is gone. Also when the
/// app-server last sent a frame, so a client can tell a quiet server from a silent one.
#[derive(Clone)]
pub struct Pending(Arc<Mutex<Waiters>>, Arc<Mutex<Instant>>);

impl Default for Pending {
    fn default() -> Self {
        Self(
            Arc::new(Mutex::new(Some(HashMap::new()))),
            Arc::new(Mutex::new(crate::clock::real_now())),
        )
    }
}

impl Pending {
    /// The app-server sent a frame.
    pub fn heard(&self) {
        *self.1.lock().unwrap_or_else(|err| err.into_inner()) = crate::clock::real_now();
    }

    /// When the app-server last sent a frame, or when the client was wired before any.
    pub fn last_heard(&self) -> Instant {
        *self.1.lock().unwrap_or_else(|err| err.into_inner())
    }

    /// The reply channel for `id`; already failed when the app-server is closed.
    pub fn register(&self, id: u64) -> oneshot::Receiver<Reply> {
        let (tx, rx) = oneshot::channel();
        match self.lock().as_mut() {
            Some(waiters) => {
                waiters.insert(id, Waiter::Plain(tx));
            }
            None => {
                let _ = tx.send(Err(RequestFailure::AppServerClosed));
            }
        }
        rx
    }

    /// Like `register`, but starts a `Work` guard when the reply lands so daemon waiters settle.
    pub fn register_tracked(&self, id: u64) -> oneshot::Receiver<TrackedReply> {
        let (tx, rx) = oneshot::channel();
        match self.lock().as_mut() {
            Some(waiters) => {
                waiters.insert(id, Waiter::Tracked(tx));
            }
            None => {
                let _ = tx.send((
                    Err(RequestFailure::AppServerClosed),
                    crate::work::Work::start(),
                ));
            }
        }
        rx
    }

    pub fn remove(&self, id: u64) -> bool {
        self.lock()
            .as_mut()
            .and_then(|waiters| waiters.remove(&id))
            .is_some()
    }

    pub fn deliver(&self, id: u64, reply: Reply) {
        if let Some(waiter) = self.lock().as_mut().and_then(|w| w.remove(&id)) {
            waiter.send(reply);
        }
    }

    /// Fail every waiting request and refuse new ones.
    pub fn close(&self) {
        for (_, waiter) in self.lock().take().into_iter().flatten() {
            waiter.send(Err(RequestFailure::AppServerClosed));
        }
    }

    pub fn is_empty(&self) -> bool {
        self.lock().as_ref().is_none_or(HashMap::is_empty)
    }

    fn lock(&self) -> MutexGuard<'_, Waiters> {
        self.0.lock().unwrap_or_else(|err| err.into_inner())
    }
}
