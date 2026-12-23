//! Cancellable OIDC orchestration; credentials stay on the app-server.

use std::sync::Arc;
use std::time::Duration;

use tokio::sync::{mpsc, oneshot};
use tokio::time::Instant;

use super::browser_sign_in::SignInHandle;
pub use super::oidc_cancel::{parse_cancel_completion, CancelCompletion, OidcCancel, OidcDone};
use super::oidc_cancel::{wait_prev, Attempt, CancelOutcome, Handoff, PrevOutcome};
use super::oidc_poll::StartOptions;
pub use super::oidc_poll::{poll, start, start_with_flow, start_with_options};
use super::oidc_sink::{EventSink, LateSink, OidcFailure};
pub use super::oidc_sink::{OidcPoll, OidcStart, OidcStatus, CANCEL_TIMEOUT_REASON};
pub use super::oidc_tenants::{
    display_org_name, list_tenants, match_suggested_tenant, select_tenant, OidcListTenants,
    OidcSelectTenant, OidcTenantOption, OidcTenantRef, SETUP_OIDC_LIST_TENANTS,
    SETUP_OIDC_SELECT_TENANT,
};
use super::rpc::OidcFlow;
use super::sign_in_flow::SignInEvent;
use crate::server::Client;
use crate::ui_event::Sender as UiSender;
use crate::work::Work;

pub const SETUP_OIDC_START: &str = "setup/oidc-start";
pub const SETUP_OIDC_POLL: &str = "setup/oidc-poll";
pub const SETUP_OIDC_CANCEL: &str = "setup/oidc-cancel";
pub const FLOW_TIMEOUT: Duration = Duration::from_secs(300);
pub const MAX_DEVICE_FLOW_TIMEOUT: Duration = Duration::from_secs(1800);
pub const POLL_INTERVAL: Duration = Duration::from_millis(250);

pub fn spawn(client: Arc<Client>) -> SignInHandle {
    spawn_with_flow(client, None, None)
}

pub fn spawn_with_flow(
    client: Arc<Client>,
    flow: Option<OidcFlow>,
    prev_done: Option<OidcDone>,
) -> SignInHandle {
    let (tx, rx) = mpsc::channel(16);
    let opts = StartOptions {
        flow,
        remove_stored_api_key: false,
        defer_api_key_cleanup: false,
        trigger: None,
    };
    let (cancel, done) = spawn_into(client, EventSink::Wizard(tx), opts, prev_done);
    SignInHandle::oidc(rx, cancel, done)
}

/// Spawn an OIDC sign-in flow for API-key migration, streaming directly into `tx`.
pub fn spawn_migration(client: Arc<Client>, tx: UiSender, generation: u64) -> OidcCancel {
    spawn_migration_with_flow(client, tx, generation, None, None)
}

pub fn spawn_migration_with_flow(
    client: Arc<Client>,
    tx: UiSender,
    generation: u64,
    flow: Option<OidcFlow>,
    prev_done: Option<OidcDone>,
) -> OidcCancel {
    let sink = EventSink::Migration { tx, generation };
    let opts = StartOptions {
        flow,
        remove_stored_api_key: true,
        defer_api_key_cleanup: true,
        trigger: None,
    };
    OidcCancel::from_channels(spawn_into(client, sink, opts, prev_done))
}

/// Spawn an OIDC sign-in flow for 401 recovery without removing local keys.
pub fn spawn_recovery(client: Arc<Client>, tx: UiSender, generation: u64) -> OidcCancel {
    spawn_recovery_with_trigger(client, tx, generation, None, "recovery", None)
}

pub fn spawn_recovery_with_flow(
    client: Arc<Client>,
    tx: UiSender,
    generation: u64,
    flow: Option<OidcFlow>,
    prev_done: Option<OidcDone>,
) -> OidcCancel {
    spawn_recovery_with_trigger(client, tx, generation, flow, "recovery", prev_done)
}

/// Spawn an OIDC sign-in flow for 401 recovery or `/login` with an explicit flow and trigger.
pub fn spawn_recovery_with_trigger(
    client: Arc<Client>,
    tx: UiSender,
    generation: u64,
    flow: Option<OidcFlow>,
    trigger: &'static str,
    prev_done: Option<OidcDone>,
) -> OidcCancel {
    let sink = EventSink::Recovery { tx, generation };
    let opts = StartOptions {
        flow,
        remove_stored_api_key: false,
        defer_api_key_cleanup: false,
        trigger: Some(trigger),
    };
    OidcCancel::from_channels(spawn_into(client, sink, opts, prev_done))
}

fn spawn_into(
    client: Arc<Client>,
    sink: EventSink,
    opts: StartOptions,
    prev_done: Option<OidcDone>,
) -> (oneshot::Sender<Work>, OidcDone) {
    let (cancel_tx, cancel_rx) = oneshot::channel();
    let (done_tx, done_rx) = oneshot::channel();
    let (late_sink, sink_id) = match prev_done.as_ref() {
        Some(prev) => prev.late_sink.redirect_or_new(sink.clone()),
        None => LateSink::new(sink.clone()),
    };
    let done = OidcDone {
        rx: done_rx,
        late_sink: late_sink.handle(),
    };
    let mut busy = Some(Work::start());
    crate::work::spawn_daemon(async move {
        let handoff = match run(
            client, &sink, &late_sink, opts, cancel_rx, &mut busy, prev_done,
        )
        .await
        {
            Ok(handoff) => handoff,
            Err(err) => {
                let _ = sink
                    .send(SignInEvent::Failed {
                        message: err.message,
                        error_type: err.error_type,
                        error_reason: err.error_reason,
                    })
                    .await;
                Handoff::Settled(Vec::new())
            }
        };
        if let Err(Handoff::Settled(events)) = done_tx.send(handoff) {
            if !events.is_empty() && late_sink.was_redirected_since(sink_id) {
                for event in events {
                    let _ = late_sink.send(event).await;
                }
            }
        }
        drop(busy);
    });
    (cancel_tx, done)
}

async fn run(
    client: Arc<Client>,
    tx: &EventSink,
    late_sink: &LateSink,
    opts: StartOptions,
    mut cancel: oneshot::Receiver<Work>,
    busy: &mut Option<Work>,
    prev_done: Option<OidcDone>,
) -> Result<Handoff, OidcFailure> {
    if let Some(prev) = prev_done {
        match wait_prev(prev, &mut cancel, busy).await {
            PrevOutcome::Events(events) => {
                for event in &events {
                    let _ = tx.send(event.clone()).await;
                }
                return Ok(Handoff::Settled(events));
            }
            PrevOutcome::Cancelled => return Ok(Handoff::Settled(Vec::new())),
            PrevOutcome::TimedOut => return Err(OidcFailure::previous_cancel_timed_out()),
            PrevOutcome::Ready => {}
        }
    }
    let deadline = Instant::from_std(crate::clock::real_now()) + FLOW_TIMEOUT;
    let Some((response, deferred)) =
        super::oidc_poll::start_for_run(&client, late_sink, deadline, opts, &mut cancel, busy)
            .await?
    else {
        return Ok(Handoff::Settled(Vec::new()));
    };
    let is_device_flow = response.flow.as_deref() == OidcFlow::Device.as_wire();
    let attempt_id = response.attempt_id.clone();
    let mut attempt = Attempt {
        client,
        id: Some(response.attempt_id),
    };
    let mut deferred_done = None;
    let stopping = match cancel.try_recv() {
        Ok(work) => Some(work),
        Err(oneshot::error::TryRecvError::Closed) => None,
        Err(oneshot::error::TryRecvError::Empty) => {
            if is_device_flow {
                if let Err(err) = tx.send(SignInEvent::DeviceFlowStarted).await {
                    if let CancelOutcome::Completed(done) =
                        attempt.cancel_and_check(busy, late_sink.clone()).await
                    {
                        let ev = done.into_event();
                        let _ = tx.send(ev.clone()).await;
                        return Ok(Handoff::Settled(vec![ev]));
                    }
                    return Err(err);
                }
            }
            tokio::select! {
                biased;
                result = super::oidc_poll::authenticate(&mut attempt, tx, busy, deadline, is_device_flow) => {
                    match result {
                        Ok(done) if deferred => {
                            deferred_done = Some(done);
                            None
                        }
                        Ok(done) => {
                            let ev = done.into_event();
                            let _ = tx.send(ev.clone()).await;
                            return Ok(Handoff::Settled(vec![ev]));
                        }
                        Err(err) => {
                            if let CancelOutcome::Completed(done) =
                                attempt.cancel_and_check(busy, late_sink.clone()).await
                            {
                                let ev = done.into_event();
                                let _ = tx.send(ev.clone()).await;
                                return Ok(Handoff::Settled(vec![ev]));
                            }
                            return Err(err);
                        }
                    }
                }
                work = &mut cancel => work.ok(),
            }
        }
    };
    let stopping = if let Some(done) = deferred_done {
        // Keep attempt.id live so Esc during tenant finalization reconciles via setup/oidc-cancel.
        attempt.id = Some(attempt_id.clone());
        match cancel.try_recv() {
            Ok(work) => Some(work),
            Err(oneshot::error::TryRecvError::Closed) => None,
            Err(oneshot::error::TryRecvError::Empty) => tokio::select! {
                biased;
                res = super::oidc_tenants::finalize_migration_tenants(
                    &attempt.client,
                    &attempt_id,
                    done,
                    tx,
                ) => {
                    attempt.id = None;
                    return res.map(Handoff::Settled);
                }
                work = &mut cancel => work.ok(),
            },
        }
    } else {
        stopping
    };
    *busy = stopping;
    match attempt.cancel_and_check(busy, late_sink.clone()).await {
        CancelOutcome::Completed(done) => {
            let ev = done.into_event();
            let _ = tx.send(ev.clone()).await;
            Ok(Handoff::Settled(vec![ev]))
        }
        CancelOutcome::Settled => Ok(Handoff::Settled(Vec::new())),
        CancelOutcome::TimedOut => Ok(Handoff::TimedOut),
    }
}
