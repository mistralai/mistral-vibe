//! OIDC attempt guard, cancellation handle, and handoff completion channel.

use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::oneshot;
use tokio::time::{timeout, timeout_at, Instant};

use super::oidc::SETUP_OIDC_CANCEL;
use super::oidc_sink::{LateSink, LateSinkHandle, OidcStart, PollCompletion};
use super::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use crate::server::{CliAuthMechanism, Client, RequestFailure};
use crate::work::Work;

pub(super) const CLEANUP_TIMEOUT: Duration = Duration::from_secs(5);
pub(super) const HANDOFF_TIMEOUT: Duration = Duration::from_secs(6);

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CancelCompletion {
    pub cli_auth_mechanism: CliAuthMechanism,
    pub stored_api_key_removal: Option<StoredApiKeyRemoval>,
    pub shell_api_key_preserved: bool,
    pub storage_notice: Option<String>,
}

pub(super) enum Handoff {
    Settled(Vec<SignInEvent>),
    TimedOut,
}

pub(super) enum PrevOutcome {
    Events(Vec<SignInEvent>),
    Ready,
    Cancelled,
    TimedOut,
}

pub(super) enum CancelOutcome {
    Completed(PollCompletion),
    Settled,
    TimedOut,
}

/// Completion handoff from a cancelled OIDC task: resolves once server-side cancel settles,
/// carrying any terminal completion or tenant-selection events that raced with cancellation.
pub struct OidcDone {
    pub(super) rx: oneshot::Receiver<Handoff>,
    pub(super) late_sink: LateSinkHandle,
}

impl OidcDone {
    /// Wait until the cancelled OIDC task finishes tearing down.
    pub async fn wait(self) {
        let _ = self.rx.await;
    }
}

/// Dropping this handle cancels the in-flight OIDC attempt on the server.
pub struct OidcCancel {
    pub(super) cancel: Option<oneshot::Sender<Work>>,
    pub(super) done: Option<OidcDone>,
}

impl OidcCancel {
    pub(super) fn from_channels((cancel, done): (oneshot::Sender<Work>, OidcDone)) -> Self {
        Self {
            cancel: Some(cancel),
            done: Some(done),
        }
    }

    /// Signal cancellation and return the completion receiver for teardown or flow handoff.
    pub fn cancel_and_take_done(mut self) -> Option<OidcDone> {
        if let Some(cancel) = self.cancel.take() {
            let _ = cancel.send(Work::start());
        }
        self.done.take()
    }
}

impl Drop for OidcCancel {
    fn drop(&mut self) {
        if let Some(cancel) = self.cancel.take() {
            let _ = cancel.send(Work::start());
        }
    }
}

pub(super) struct Attempt {
    pub client: Arc<Client>,
    pub id: Option<String>,
}

impl Attempt {
    /// Cancel on the server within `CLEANUP_TIMEOUT`, finishing any slow rebind in the background.
    pub async fn cancel_and_check(
        &mut self,
        busy: &mut Option<Work>,
        late_sink: LateSink,
    ) -> CancelOutcome {
        let Some(id) = self.id.take() else {
            return CancelOutcome::Settled;
        };
        let Ok(mut reply) = self
            .client
            .send_now(SETUP_OIDC_CANCEL, json!({"attemptId": id}))
        else {
            return CancelOutcome::Settled;
        };
        match timeout(CLEANUP_TIMEOUT, &mut reply).await {
            Ok(res) => match res
                .ok()
                .and_then(Result::ok)
                .and_then(|v| parse_cancel_completion(&v))
            {
                Some(done) => CancelOutcome::Completed(done.into()),
                None => CancelOutcome::Settled,
            },
            Err(_) => {
                busy.take();
                crate::work::spawn_daemon(async move {
                    if let Ok(Ok(Ok(val))) = timeout(super::oidc::FLOW_TIMEOUT, reply).await {
                        if let Some(done) = parse_cancel_completion(&val) {
                            let _ = late_sink.send_completed(done.into()).await;
                        }
                    }
                });
                CancelOutcome::TimedOut
            }
        }
    }
}

/// Clean up a `setup/oidc-start` RPC that was cancelled while still in flight if it later replies.
pub(super) fn cancel_late_start(
    client: Arc<Client>,
    late_sink: LateSink,
    deadline: Instant,
    mut rx: oneshot::Receiver<Result<Value, RequestFailure>>,
    mut cleanup_work: Option<Work>,
) {
    crate::work::spawn_daemon(async move {
        let grace = Instant::from_std(crate::clock::real_now()) + CLEANUP_TIMEOUT;
        let value = match timeout_at(deadline.min(grace), &mut rx).await {
            Ok(Ok(Ok(value))) => Some(value),
            Ok(_) => None,
            Err(_) => {
                // Release tracked work past the grace window so replay/shutdown never hangs,
                // while still cancelling if the stalled start eventually replies.
                cleanup_work.take();
                match timeout_at(deadline, rx).await {
                    Ok(Ok(Ok(value))) => Some(value),
                    _ => None,
                }
            }
        };
        if let Some(resp) = value.and_then(|v| serde_json::from_value::<OidcStart>(v).ok()) {
            let mut late = Attempt {
                client,
                id: Some(resp.attempt_id),
            };
            if let CancelOutcome::Completed(done) = late
                .cancel_and_check(&mut cleanup_work, late_sink.clone())
                .await
            {
                let _ = late_sink.send_completed(done).await;
            }
        }
        drop(cleanup_work);
    });
}

/// Wait (hard-bounded) for a cancelled previous OIDC task to settle before starting a new flow.
pub(super) async fn wait_prev(
    mut prev: OidcDone,
    cancel: &mut oneshot::Receiver<Work>,
    busy: &mut Option<Work>,
) -> PrevOutcome {
    let mut cancelled = false;
    let mut grace_active = true;
    let grace = crate::clock::sleep_real(CLEANUP_TIMEOUT);
    let limit = crate::clock::sleep_real(HANDOFF_TIMEOUT);
    tokio::pin!(grace, limit);
    loop {
        tokio::select! {
            biased;
            res = &mut prev.rx => {
                if !cancelled {
                    match cancel.try_recv() {
                        Ok(work) => {
                            if grace_active {
                                *busy = Some(work);
                            }
                            cancelled = true;
                        }
                        Err(oneshot::error::TryRecvError::Closed) => {
                            busy.take();
                            cancelled = true;
                        }
                        Err(oneshot::error::TryRecvError::Empty) => {}
                    }
                }
                return match res {
                    Ok(Handoff::Settled(events)) if !events.is_empty() => {
                        PrevOutcome::Events(events)
                    }
                    Ok(Handoff::TimedOut) if !cancelled => PrevOutcome::TimedOut,
                    _ if cancelled => PrevOutcome::Cancelled,
                    _ => PrevOutcome::Ready,
                };
            }
            work = &mut *cancel, if !cancelled => {
                if grace_active {
                    *busy = work.ok();
                }
                cancelled = true;
            }
            _ = &mut grace, if grace_active => {
                busy.take();
                grace_active = false;
            }
            _ = &mut limit => {
                busy.take();
                return if cancelled {
                    PrevOutcome::Cancelled
                } else {
                    PrevOutcome::TimedOut
                };
            }
        }
    }
}

pub fn parse_cancel_completion(value: &Value) -> Option<CancelCompletion> {
    let str_field = |k| value.get(k).and_then(Value::as_str);
    Some(CancelCompletion {
        cli_auth_mechanism: str_field("cliAuthMechanism").and_then(CliAuthMechanism::from_wire)?,
        stored_api_key_removal: str_field("storedApiKeyRemoval")
            .and_then(StoredApiKeyRemoval::from_wire),
        shell_api_key_preserved: value
            .get("shellApiKeyPreserved")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        storage_notice: str_field("storageNotice").map(str::to_owned),
    })
}

impl Drop for Attempt {
    fn drop(&mut self) {
        let Some(id) = self.id.take() else {
            return;
        };
        // Queue cancellation now; only its acknowledgement needs a bounded task.
        if let Ok(reply) = self
            .client
            .send_now(SETUP_OIDC_CANCEL, json!({"attemptId": id}))
        {
            crate::work::spawn(async move {
                let _ = timeout(CLEANUP_TIMEOUT, reply).await;
            });
        }
    }
}
