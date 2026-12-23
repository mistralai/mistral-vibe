//! OIDC start/poll RPC helpers and polling loop.

use std::sync::Arc;
use std::time::Duration;

use serde_json::json;
use tokio::sync::oneshot;
use tokio::time::{timeout_at, Instant};

use super::oidc::{MAX_DEVICE_FLOW_TIMEOUT, POLL_INTERVAL, SETUP_OIDC_POLL, SETUP_OIDC_START};
use super::oidc_cancel::{cancel_late_start, Attempt};
use super::oidc_sink::{
    EventSink, LateSink, OidcFailure, OidcPoll, OidcStart, OidcStatus, PollCompletion,
};
use super::rpc::{call, is_unknown_param, OidcFlow, SetupError};
use super::sign_in_flow::{OidcFallbackReason, SignInEvent, SignInStatus, StoredApiKeyRemoval};
use crate::server::{CliAuthMechanism, Client, RequestFailure, RpcError};
use crate::work::Work;

const DEVICE_DEADLINE_GRACE: Duration = Duration::from_secs(30);

pub(super) struct StartOptions {
    pub flow: Option<OidcFlow>,
    pub remove_stored_api_key: bool,
    pub defer_api_key_cleanup: bool,
    pub trigger: Option<&'static str>,
}

pub async fn start(client: &Client) -> Result<OidcStart, SetupError> {
    start_with_options(client, None, false, false, None).await
}

pub async fn start_with_flow(
    client: &Client,
    flow: Option<OidcFlow>,
) -> Result<OidcStart, SetupError> {
    start_with_options(client, flow, false, false, None).await
}

pub(super) fn start_params(
    flow: Option<OidcFlow>,
    remove_stored_api_key: bool,
    defer_api_key_cleanup: bool,
    trigger: Option<&str>,
) -> serde_json::Value {
    let mut params = serde_json::Map::new();
    if let Some(wire) = flow.and_then(OidcFlow::as_wire) {
        params.insert("flow".into(), json!(wire));
    }
    if remove_stored_api_key {
        params.insert("removeStoredApiKey".into(), json!(true));
    }
    if defer_api_key_cleanup {
        params.insert("deferApiKeyCleanup".into(), json!(true));
    }
    if let Some(trigger) = trigger {
        params.insert("trigger".into(), json!(trigger));
    }
    serde_json::Value::Object(params)
}

pub async fn start_with_options(
    client: &Client,
    flow: Option<OidcFlow>,
    remove_stored_api_key: bool,
    defer_api_key_cleanup: bool,
    trigger: Option<&str>,
) -> Result<OidcStart, SetupError> {
    let params = start_params(flow, remove_stored_api_key, defer_api_key_cleanup, trigger);
    let value = call(client, SETUP_OIDC_START, params).await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

fn check_cancelled(cancel: &mut oneshot::Receiver<Work>, busy: &mut Option<Work>) -> bool {
    match cancel.try_recv() {
        Ok(work) => {
            *busy = Some(work);
            true
        }
        Err(oneshot::error::TryRecvError::Closed) => {
            busy.take();
            true
        }
        Err(oneshot::error::TryRecvError::Empty) => false,
    }
}

fn map_reply(
    reply: Result<Result<serde_json::Value, RequestFailure>, oneshot::error::RecvError>,
) -> Result<serde_json::Value, Box<RpcError>> {
    match reply {
        Ok(Ok(value)) => Ok(value),
        Ok(Err(RequestFailure::Rpc(error))) => Err(Box::new(error)),
        Ok(Err(RequestFailure::AppServerClosed)) => Err(Box::new(RpcError::synthetic(
            "transport",
            "app-server closed",
        ))),
        Ok(Err(failure @ RequestFailure::FrameTooLarge(_))) => Err(Box::new(RpcError::synthetic(
            "transport",
            &failure.to_string(),
        ))),
        Err(_) => Err(Box::new(RpcError::synthetic(
            "transport",
            "response channel dropped",
        ))),
    }
}

async fn send_start_or_cancel(
    client: &Arc<Client>,
    late_sink: &LateSink,
    deadline: Instant,
    is_device_flow: bool,
    params: serde_json::Value,
    cancel: &mut oneshot::Receiver<Work>,
    busy: &mut Option<Work>,
) -> Result<Option<Result<serde_json::Value, Box<RpcError>>>, OidcFailure> {
    let mut rx = match client.send_now(SETUP_OIDC_START, params) {
        Ok(rx) => rx,
        Err(error) => {
            return Ok(Some(Err(Box::new(RpcError::synthetic(
                "send",
                &error.to_string(),
            )))));
        }
    };
    let res = tokio::select! {
        biased;
        res = timeout_at(deadline, &mut rx) => res,
        work = &mut *cancel => {
            let cleanup = work.ok().or_else(|| busy.take());
            busy.take();
            cancel_late_start(client.clone(), late_sink.clone(), deadline, rx, cleanup);
            return Ok(None);
        }
    };
    let reply = res.map_err(|_| OidcFailure::expired(is_device_flow))?;
    Ok(Some(map_reply(reply)))
}

/// Start OIDC sign-in with cancellation support and ADR 0014 `deferApiKeyCleanup` fallback.
pub(super) async fn start_for_run(
    client: &Arc<Client>,
    late_sink: &LateSink,
    deadline: Instant,
    opts: StartOptions,
    cancel: &mut oneshot::Receiver<Work>,
    busy: &mut Option<Work>,
) -> Result<Option<(OidcStart, bool)>, OidcFailure> {
    if check_cancelled(cancel, busy) {
        return Ok(None);
    }
    let is_device = opts.flow == Some(OidcFlow::Device);
    let params = start_params(
        opts.flow,
        opts.remove_stored_api_key,
        opts.defer_api_key_cleanup,
        opts.trigger,
    );
    let Some(first) =
        send_start_or_cancel(client, late_sink, deadline, is_device, params, cancel, busy).await?
    else {
        return Ok(None);
    };
    match first {
        Ok(value) => serde_json::from_value(value)
            .map(|resp| Some((resp, opts.defer_api_key_cleanup)))
            .map_err(|e| OidcFailure::from_setup_error(SetupError::Failed(e.to_string()))),
        Err(ref err)
            if opts.defer_api_key_cleanup && is_unknown_param(err, "deferApiKeyCleanup") =>
        {
            if check_cancelled(cancel, busy) {
                return Ok(None);
            }
            let fallback_params =
                start_params(opts.flow, opts.remove_stored_api_key, false, opts.trigger);
            let Some(second) = send_start_or_cancel(
                client,
                late_sink,
                deadline,
                is_device,
                fallback_params,
                cancel,
                busy,
            )
            .await?
            else {
                return Ok(None);
            };
            let value = second.map_err(|e| OidcFailure::from_start_rpc_error(*e))?;
            serde_json::from_value(value)
                .map(|resp| Some((resp, false)))
                .map_err(|e| OidcFailure::from_setup_error(SetupError::Failed(e.to_string())))
        }
        Err(err) => Err(OidcFailure::from_start_rpc_error(*err)),
    }
}

pub async fn poll(client: &Client, attempt_id: &str) -> Result<OidcPoll, SetupError> {
    let value = call(client, SETUP_OIDC_POLL, json!({"attemptId": attempt_id})).await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

pub(super) async fn authenticate(
    attempt: &mut Attempt,
    tx: &EventSink,
    busy: &mut Option<Work>,
    mut deadline: Instant,
    mut is_device_flow: bool,
) -> Result<PollCompletion, OidcFailure> {
    let mut prompted = false;
    loop {
        let id = attempt.id.as_deref().expect("active attempt");
        let result = timeout_at(deadline, poll(&attempt.client, id))
            .await
            .map_err(|_| OidcFailure::expired(is_device_flow))?
            .map_err(OidcFailure::from_setup_error)?;
        if !prompted {
            let fallback_reason = result
                .fallback_reason
                .as_deref()
                .and_then(OidcFallbackReason::from_wire);
            if let (Some(uri), Some(code)) =
                (result.verification_uri.as_ref(), result.user_code.as_ref())
            {
                is_device_flow = true;
                if let Some(secs) = result.expires_in {
                    let bounded =
                        Duration::from_secs(secs.clamp(30, MAX_DEVICE_FLOW_TIMEOUT.as_secs()));
                    deadline = Instant::from_std(crate::clock::real_now())
                        + bounded
                        + DEVICE_DEADLINE_GRACE;
                }
                tx.send(SignInEvent::DeviceCodeReady {
                    verification_uri: uri.clone(),
                    verification_uri_complete: result.verification_uri_complete.clone(),
                    user_code: code.clone(),
                    fallback_reason,
                })
                .await?;
                tx.send(SignInEvent::StatusChanged(SignInStatus::Waiting))
                    .await?;
                prompted = true;
            } else if let Some(url) = result.authorization_url {
                is_device_flow = false;
                tx.send(SignInEvent::Started {
                    sign_in_url: url.clone(),
                })
                .await?;
                tx.send(SignInEvent::StatusChanged(SignInStatus::OpeningBrowser))
                    .await?;
                crate::external_url::open(&url);
                tx.send(SignInEvent::StatusChanged(SignInStatus::Waiting))
                    .await?;
                prompted = true;
            } else if !is_device_flow && fallback_reason.is_some() {
                is_device_flow = true;
                tx.send(SignInEvent::DeviceFlowStarted).await?;
            }
        }
        match result.status {
            OidcStatus::Waiting => {}
            OidcStatus::Exchanging => {
                tx.send(SignInEvent::StatusChanged(SignInStatus::Exchanging))
                    .await?;
            }
            OidcStatus::Failed => {
                return Err(OidcFailure::from_poll(
                    result.detail,
                    result.error_type,
                    result.error_reason,
                ))
            }
            OidcStatus::Completed => {
                attempt.id = None;
                tx.send(SignInEvent::StatusChanged(SignInStatus::Completed))
                    .await?;
                return Ok(PollCompletion {
                    cli_auth_mechanism: result
                        .cli_auth_mechanism
                        .as_deref()
                        .and_then(CliAuthMechanism::from_wire),
                    stored_api_key_removal: result
                        .stored_api_key_removal
                        .as_deref()
                        .and_then(StoredApiKeyRemoval::from_wire),
                    shell_api_key_preserved: result.shell_api_key_preserved,
                    storage_notice: result.storage_notice,
                });
            }
        }
        busy.take();
        timeout_at(deadline, crate::clock::sleep_real(POLL_INTERVAL))
            .await
            .map_err(|_| OidcFailure::expired(is_device_flow))?;
    }
}
