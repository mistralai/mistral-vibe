//! Cancellable OIDC orchestration; credentials stay on the app-server.

use std::sync::Arc;
use std::time::Duration;

use serde::Deserialize;
use serde_json::json;
use tokio::sync::{mpsc, oneshot};
use tokio::time::{timeout_at, Instant};

use super::browser_sign_in::SignInHandle;
pub use super::oidc_sink::OidcCancel;
use super::oidc_sink::{Attempt, EventSink};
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

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OidcStart {
    pub attempt_id: String,
    #[serde(default)]
    pub flow: Option<String>,
}

#[derive(Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OidcStatus {
    Waiting,
    Exchanging,
    Completed,
    Failed,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OidcPoll {
    pub status: OidcStatus,
    pub authorization_url: Option<String>,
    pub detail: Option<String>,
    #[serde(default)]
    pub verification_uri: Option<String>,
    #[serde(default)]
    pub verification_uri_complete: Option<String>,
    #[serde(default)]
    pub user_code: Option<String>,
    #[serde(default)]
    pub expires_in: Option<u64>,
    #[serde(default)]
    pub cli_auth_mechanism: Option<String>,
    #[serde(default)]
    pub stored_api_key_removal: Option<String>,
}

struct PollCompletion {
    cli_auth_mechanism: Option<CliAuthMechanism>,
    stored_api_key_removal: Option<StoredApiKeyRemoval>,
}

pub async fn start(client: &Client) -> Result<OidcStart, SetupError> {
    start_with_options(client, None, false).await
}

pub async fn start_with_flow(client: &Client, flow: Option<&str>) -> Result<OidcStart, SetupError> {
    start_with_options(client, flow, false).await
}

pub async fn start_with_options(
    client: &Client,
    flow: Option<&str>,
    remove_stored_api_key: bool,
) -> Result<OidcStart, SetupError> {
    let mut params = serde_json::Map::new();
    if let Some(flow) = flow {
        params.insert("flow".into(), json!(flow));
    }
    if remove_stored_api_key {
        params.insert("removeStoredApiKey".into(), json!(true));
    }
    let value = call(client, SETUP_OIDC_START, serde_json::Value::Object(params)).await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

pub async fn poll(client: &Client, attempt_id: &str) -> Result<OidcPoll, SetupError> {
    let value = call(client, SETUP_OIDC_POLL, json!({"attemptId": attempt_id})).await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

pub fn spawn(client: Arc<Client>) -> SignInHandle {
    let (tx, rx) = mpsc::channel(16);
    SignInHandle::oidc(rx, spawn_into(client, EventSink::Wizard(tx), false))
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
    OidcCancel(Some(spawn_into(client, sink, true)))
}

fn spawn_into(
    client: Arc<Client>,
    sink: EventSink,
    remove_stored_api_key: bool,
) -> oneshot::Sender<Work> {
    let (cancel_tx, cancel_rx) = oneshot::channel();
    // Busy from the spawn until the flow first parks on a poll or ends.
    let mut busy = Some(Work::start());
    crate::work::spawn_daemon(async move {
        if let Err(message) = run(client, &sink, cancel_rx, &mut busy, remove_stored_api_key).await
        {
            let _ = sink.send(SignInEvent::Failed { message }).await;
        }
        // Outlives `run`: a failure's event and the attempt's cancel are sent before it drops.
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
) -> Result<(), String> {
    let deadline = Instant::from_std(crate::clock::real_now()) + FLOW_TIMEOUT;
    // Learn the attempt ID even when cancellation is queued during start.
    let response = timeout_at(
        deadline,
        start_with_options(&client, None, remove_stored_api_key),
    )
    .await
    .map_err(|_| "Browser sign-in expired.".to_owned())?
    .map_err(error_message)?;
    let is_device_flow = response.flow.as_deref() == Some("device");
    let mut attempt = Attempt {
        client,
        id: Some(response.attempt_id),
    };
    if is_device_flow {
        tx.send(SignInEvent::DeviceFlowStarted).await?;
    }
    let stopping = match cancel.try_recv() {
        Ok(work) => Some(work),
        Err(oneshot::error::TryRecvError::Closed) => None,
        Err(oneshot::error::TryRecvError::Empty) => tokio::select! {
            biased;
            // Prefer an already-resolved completion over a same-tick cancel.
            result = authenticate(&mut attempt, tx, busy, deadline, is_device_flow) => {
                match result {
                    Ok(done) => return send_completed(tx, done).await,
                    Err(err) => {
                        if let Some(done) = attempt.cancel_and_check_bounded(busy, tx.clone()).await
                        {
                            return send_completed(tx, done.into()).await;
                        }
                        return Err(err);
                    }
                }
            }
            work = &mut cancel => work.ok(),
        },
    };
    *busy = stopping;
    if let Some(done) = attempt.cancel_and_check(busy).await {
        let _ = send_completed(tx, done.into()).await;
    }
    Ok(())
}

impl From<super::oidc_sink::CancelCompletion> for PollCompletion {
    fn from(value: super::oidc_sink::CancelCompletion) -> Self {
        Self {
            cli_auth_mechanism: Some(value.cli_auth_mechanism),
            stored_api_key_removal: value.stored_api_key_removal,
        }
    }
}

async fn send_completed(tx: &EventSink, done: PollCompletion) -> Result<(), String> {
    tx.send(SignInEvent::OidcCompleted {
        cli_auth_mechanism: done.cli_auth_mechanism,
        stored_api_key_removal: done.stored_api_key_removal,
    })
    .await
}

async fn authenticate(
    attempt: &mut Attempt,
    tx: &EventSink,
    busy: &mut Option<Work>,
    mut deadline: Instant,
    mut is_device_flow: bool,
) -> Result<PollCompletion, String> {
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
        .map_err(|_| expired_message(is_device_flow))?
        .map_err(error_message)?;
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
                status(tx, SignInStatus::Waiting).await?;
                prompted = true;
            } else if let Some(url) = result.authorization_url {
                is_device_flow = false;
                tx.send(SignInEvent::Started {
                    sign_in_url: url.clone(),
                })
                .await?;
                status(tx, SignInStatus::OpeningBrowser).await?;
                crate::external_url::open(&url);
                status(tx, SignInStatus::Waiting).await?;
                prompted = true;
            }
        }
        match result.status {
            OidcStatus::Waiting => {}
            OidcStatus::Exchanging => status(tx, SignInStatus::Exchanging).await?,
            OidcStatus::Failed => {
                return Err(result.detail.unwrap_or_else(|| "Sign-in failed.".into()))
            }
            OidcStatus::Completed => {
                attempt.id = None;
                status(tx, SignInStatus::Completed).await?;
                let cli_auth_mechanism = result
                    .cli_auth_mechanism
                    .as_deref()
                    .and_then(CliAuthMechanism::from_wire);
                let stored_api_key_removal = result
                    .stored_api_key_removal
                    .as_deref()
                    .and_then(StoredApiKeyRemoval::from_wire);
                return Ok(PollCompletion {
                    cli_auth_mechanism,
                    stored_api_key_removal,
                });
            }
        }
        busy.take();
        timeout_at(deadline, crate::clock::sleep_real(POLL_INTERVAL))
            .await
            .map_err(|_| expired_message(is_device_flow))?;
    }
}

fn expired_message(is_device_flow: bool) -> String {
    if is_device_flow {
        "Device sign-in expired.".to_owned()
    } else {
        "Browser sign-in expired.".to_owned()
    }
}

async fn status(tx: &EventSink, value: SignInStatus) -> Result<(), String> {
    tx.send(SignInEvent::StatusChanged(value)).await
}

fn error_message(error: SetupError) -> String {
    match error {
        SetupError::Unavailable => "This app-server does not support OIDC sign-in.".into(),
        SetupError::Failed(message) => message,
    }
}
