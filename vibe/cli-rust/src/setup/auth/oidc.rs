//! Cancellable OIDC orchestration; credentials stay on the app-server.

use std::sync::Arc;
use std::time::Duration;

use serde_json::json;
use tokio::sync::{mpsc, oneshot};
use tokio::time::{timeout_at, Instant};

use super::browser_sign_in::SignInHandle;
use super::oidc_sink::{Attempt, EventSink, OidcFailure, PollCompletion};
pub use super::oidc_sink::{OidcCancel, OidcPoll, OidcStart, OidcStatus};
pub use super::oidc_tenants::{
    display_org_name, list_tenants, match_suggested_tenant, select_tenant, OidcListTenants,
    OidcSelectTenant, OidcTenantOption, OidcTenantRef, SETUP_OIDC_LIST_TENANTS,
    SETUP_OIDC_SELECT_TENANT,
};
use super::rpc::{call, SetupError};
use super::sign_in_flow::{SignInEvent, SignInStatus, StoredApiKeyRemoval};
use crate::server::{CliAuthMechanism, Client};
use crate::work::Work;

pub const SETUP_OIDC_START: &str = "setup/oidc-start";
pub const SETUP_OIDC_POLL: &str = "setup/oidc-poll";
pub const SETUP_OIDC_CANCEL: &str = "setup/oidc-cancel";
pub const FLOW_TIMEOUT: Duration = Duration::from_secs(300);
pub const MAX_DEVICE_FLOW_TIMEOUT: Duration = Duration::from_secs(1800);
const DEVICE_DEADLINE_GRACE: Duration = Duration::from_secs(30);
pub const POLL_INTERVAL: Duration = Duration::from_millis(250);

pub async fn start(client: &Client) -> Result<OidcStart, SetupError> {
    start_with_options(client, None, false, false).await
}

pub async fn start_with_flow(client: &Client, flow: Option<&str>) -> Result<OidcStart, SetupError> {
    start_with_options(client, flow, false, false).await
}

pub(super) fn start_params(
    flow: Option<&str>,
    remove_stored_api_key: bool,
    defer_api_key_cleanup: bool,
) -> serde_json::Value {
    let mut params = serde_json::Map::new();
    if let Some(flow) = flow {
        params.insert("flow".into(), json!(flow));
    }
    if remove_stored_api_key {
        params.insert("removeStoredApiKey".into(), json!(true));
    }
    if defer_api_key_cleanup {
        params.insert("deferApiKeyCleanup".into(), json!(true));
    }
    serde_json::Value::Object(params)
}

pub async fn start_with_options(
    client: &Client,
    flow: Option<&str>,
    remove_stored_api_key: bool,
    defer_api_key_cleanup: bool,
) -> Result<OidcStart, SetupError> {
    let params = start_params(flow, remove_stored_api_key, defer_api_key_cleanup);
    let value = call(client, SETUP_OIDC_START, params).await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

pub async fn poll(client: &Client, attempt_id: &str) -> Result<OidcPoll, SetupError> {
    let value = call(client, SETUP_OIDC_POLL, json!({"attemptId": attempt_id})).await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

pub fn spawn(client: Arc<Client>) -> SignInHandle {
    let (tx, rx) = mpsc::channel(16);
    SignInHandle::oidc(rx, spawn_into(client, EventSink::Wizard(tx), false, false))
}

/// Spawn an OIDC sign-in flow for API-key migration, streaming directly into `ui_tx`.
pub fn spawn_migration(
    client: Arc<Client>,
    ui_tx: crate::ui_event::Sender,
    generation: u64,
) -> OidcCancel {
    let sink = EventSink::Migration {
        tx: ui_tx,
        generation,
    };
    OidcCancel(Some(spawn_into(client, sink, true, true)))
}

fn spawn_into(
    client: Arc<Client>,
    sink: EventSink,
    remove_stored_api_key: bool,
    defer_api_key_cleanup: bool,
) -> oneshot::Sender<Work> {
    let (cancel_tx, cancel_rx) = oneshot::channel();
    let mut busy = Some(Work::start());
    crate::work::spawn_daemon(async move {
        if let Err(err) = run(
            client,
            &sink,
            cancel_rx,
            &mut busy,
            remove_stored_api_key,
            defer_api_key_cleanup,
        )
        .await
        {
            let _ = sink
                .send(SignInEvent::Failed {
                    message: err.message,
                    error_type: err.error_type,
                    error_reason: err.error_reason,
                })
                .await;
        }
        drop(busy);
    });
    cancel_tx
}

async fn run(
    client: Arc<Client>,
    tx: &EventSink,
    mut cancel: oneshot::Receiver<Work>,
    busy: &mut Option<Work>,
    remove_stored_api_key: bool,
    defer_api_key_cleanup: bool,
) -> Result<(), OidcFailure> {
    let deadline = Instant::from_std(crate::clock::real_now()) + FLOW_TIMEOUT;
    let (response, deferred) = super::oidc_tenants::start_for_run(
        &client,
        deadline,
        remove_stored_api_key,
        defer_api_key_cleanup,
    )
    .await?;
    let is_device_flow = response.flow.as_deref() == Some("device");
    let attempt_id = response.attempt_id.clone();
    let mut attempt = Attempt {
        client,
        id: Some(response.attempt_id),
    };
    if is_device_flow {
        tx.send(SignInEvent::DeviceFlowStarted).await?;
    }
    let mut deferred_done = None;
    let stopping = match cancel.try_recv() {
        Ok(work) => Some(work),
        Err(oneshot::error::TryRecvError::Closed) => None,
        Err(oneshot::error::TryRecvError::Empty) => tokio::select! {
            biased;
            result = authenticate(&mut attempt, tx, busy, deadline, is_device_flow) => {
                match result {
                    Ok(done) if deferred => {
                        deferred_done = Some(done);
                        None
                    }
                    Ok(done) => return tx.send_completed(done).await,
                    Err(err) => {
                        if let Some(done) = attempt.cancel_and_check_bounded(busy, tx.clone()).await {
                            return tx.send_completed(done.into()).await;
                        }
                        return Err(err);
                    }
                }
            }
            work = &mut cancel => work.ok(),
        },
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
                    return res;
                }
                work = &mut cancel => work.ok(),
            },
        }
    } else {
        stopping
    };
    *busy = stopping;
    if let Some(done) = attempt.cancel_and_check(busy).await {
        let _ = tx.send_completed(done.into()).await;
    }
    Ok(())
}

async fn authenticate(
    attempt: &mut Attempt,
    tx: &EventSink,
    busy: &mut Option<Work>,
    mut deadline: Instant,
    mut is_device_flow: bool,
) -> Result<PollCompletion, OidcFailure> {
    let mut prompted = false;
    loop {
        let result = timeout_at(
            deadline,
            poll(
                &attempt.client,
                attempt.id.as_deref().expect("active attempt"),
            ),
        )
        .await
        .map_err(|_| OidcFailure::expired(is_device_flow))?
        .map_err(OidcFailure::from_setup_error)?;
        if !prompted {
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
                });
            }
        }
        busy.take();
        timeout_at(deadline, crate::clock::sleep_real(POLL_INTERVAL))
            .await
            .map_err(|_| OidcFailure::expired(is_device_flow))?;
    }
}
