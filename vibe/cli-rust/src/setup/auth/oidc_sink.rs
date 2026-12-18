//! Event sinks, attempt guard, and cancellation handle for OIDC sign-in tasks.

use std::sync::Arc;
use std::time::Duration;

use serde::Deserialize;
use serde_json::{json, Value};
use tokio::sync::{mpsc, oneshot};
use tokio::time::timeout;

use super::oidc::SETUP_OIDC_CANCEL;
use super::rpc::SetupError;
use super::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use crate::server::{CliAuthMechanism, Client};
use crate::ui_event::{Sender as UiSender, UiEvent};
use crate::work::Work;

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
    pub error_type: Option<String>,
    pub error_reason: Option<String>,
    pub verification_uri: Option<String>,
    pub verification_uri_complete: Option<String>,
    pub user_code: Option<String>,
    pub expires_in: Option<u64>,
    #[serde(default)]
    pub fallback_reason: Option<String>,
    #[serde(default)]
    pub cli_auth_mechanism: Option<String>,
    pub stored_api_key_removal: Option<String>,
    #[serde(default)]
    pub shell_api_key_preserved: bool,
    pub storage_notice: Option<String>,
}

const CLEANUP_TIMEOUT: Duration = Duration::from_secs(5);

pub(super) struct OidcFailure {
    pub message: String,
    pub error_type: Option<String>,
    pub error_reason: Option<String>,
}

impl OidcFailure {
    pub(super) fn from_poll(
        detail: Option<String>,
        error_type: Option<String>,
        error_reason: Option<String>,
    ) -> Self {
        let error_type = error_type.filter(|value| !value.is_empty());
        let error_reason = error_reason
            .filter(|value| !value.is_empty())
            .or_else(|| error_type.clone());
        Self {
            message: detail.unwrap_or_else(|| "Sign-in failed.".into()),
            error_type,
            error_reason,
        }
    }

    fn new(message: impl Into<String>, error_type: &str, error_reason: &str) -> Self {
        Self {
            message: message.into(),
            error_type: Some(error_type.into()),
            error_reason: Some(error_reason.into()),
        }
    }

    pub(super) fn from_setup_error(error: SetupError) -> Self {
        match error {
            SetupError::Unavailable => Self::new(
                "This app-server does not support OIDC sign-in.",
                "client_error",
                "unavailable",
            ),
            SetupError::Failed(message) => Self::new(message, "client_error", "rpc_error"),
        }
    }

    pub(super) fn expired(is_device_flow: bool) -> Self {
        let (msg, reason) = if is_device_flow {
            ("Device sign-in expired.", "timeout")
        } else {
            ("Browser sign-in expired.", "browser_timeout")
        };
        Self::new(msg, "unexpected_error", reason)
    }

    pub(super) fn cancelled() -> Self {
        Self::new("Sign-in cancelled.", "cancelled", "cancelled")
    }
}

pub(super) struct PollCompletion {
    pub cli_auth_mechanism: Option<CliAuthMechanism>,
    pub stored_api_key_removal: Option<StoredApiKeyRemoval>,
    pub shell_api_key_preserved: bool,
    pub storage_notice: Option<String>,
}

impl From<CancelCompletion> for PollCompletion {
    fn from(value: CancelCompletion) -> Self {
        Self {
            cli_auth_mechanism: Some(value.cli_auth_mechanism),
            stored_api_key_removal: value.stored_api_key_removal,
            shell_api_key_preserved: value.shell_api_key_preserved,
            storage_notice: value.storage_notice,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CancelCompletion {
    pub cli_auth_mechanism: CliAuthMechanism,
    pub stored_api_key_removal: Option<StoredApiKeyRemoval>,
    pub shell_api_key_preserved: bool,
    pub storage_notice: Option<String>,
}

/// Dropping this handle cancels the in-flight OIDC migration attempt on the server.
pub struct OidcCancel {
    pub(super) cancel: Option<oneshot::Sender<Work>>,
    pub(super) done: Option<oneshot::Receiver<()>>,
}

impl OidcCancel {
    pub(super) fn from_channels(
        (cancel, done): (oneshot::Sender<Work>, oneshot::Receiver<()>),
    ) -> Self {
        Self {
            cancel: Some(cancel),
            done: Some(done),
        }
    }

    /// Signal cancellation and return the completion receiver for bounded exit teardown.
    pub fn cancel_and_take_done(mut self) -> Option<oneshot::Receiver<()>> {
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
    /// Cancel on the server and report if the attempt had already completed and rebound.
    pub async fn cancel_and_check(&mut self, busy: &mut Option<Work>) -> Option<PollCompletion> {
        let id = self.id.take()?;
        let mut reply = self
            .client
            .send_now(SETUP_OIDC_CANCEL, json!({"attemptId": id}))
            .ok()?;
        let value = match timeout(CLEANUP_TIMEOUT, &mut reply).await {
            Ok(res) => res.ok()?.ok()?,
            // Release busy after the grace window, but keep waiting for a slow save/cleanup so a late rebind is never dropped.
            Err(_) => {
                busy.take();
                reply.await.ok()?.ok()?
            }
        };
        parse_cancel_completion(&value).map(Into::into)
    }

    /// Bounded variant for error paths: returns after `CLEANUP_TIMEOUT` so UI errors surface, while finishing any late rebind in the background.
    pub async fn cancel_and_check_bounded(
        &mut self,
        busy: &mut Option<Work>,
        tx: EventSink,
    ) -> Option<PollCompletion> {
        let id = self.id.take()?;
        let mut reply = self
            .client
            .send_now(SETUP_OIDC_CANCEL, json!({"attemptId": id}))
            .ok()?;
        match timeout(CLEANUP_TIMEOUT, &mut reply).await {
            Ok(res) => parse_cancel_completion(&res.ok()?.ok()?).map(Into::into),
            Err(_) => {
                busy.take();
                crate::work::spawn_daemon(async move {
                    if let Ok(Ok(val)) = reply.await {
                        if let Some(done) = parse_cancel_completion(&val) {
                            let _ = tx.send_completed(done.into()).await;
                        }
                    }
                });
                None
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

#[derive(Clone)]
pub(super) enum EventSink {
    Wizard(mpsc::Sender<SignInEvent>),
    Migration { tx: UiSender, generation: u64 },
    Recovery { tx: UiSender, generation: u64 },
}

impl EventSink {
    pub(super) async fn send_completed(&self, done: PollCompletion) -> Result<(), OidcFailure> {
        self.send(SignInEvent::OidcCompleted {
            cli_auth_mechanism: done.cli_auth_mechanism,
            stored_api_key_removal: done.stored_api_key_removal,
            shell_api_key_preserved: done.shell_api_key_preserved,
            storage_notice: done.storage_notice,
        })
        .await
    }

    pub(super) async fn send(&self, event: SignInEvent) -> Result<(), OidcFailure> {
        let sent = match self {
            Self::Wizard(tx) => tx.send(event).await.is_ok(),
            Self::Migration { tx, generation: g } => {
                let ev = crate::oidc_migration::Event {
                    generation: *g,
                    event,
                };
                tx.send(UiEvent::OidcMigration(ev)).await.is_ok()
            }
            Self::Recovery { tx, generation: g } => {
                let ev = crate::oidc_recovery::Event {
                    generation: *g,
                    event,
                };
                tx.send(UiEvent::OidcRecovery(ev)).await.is_ok()
            }
        };
        if sent {
            Ok(())
        } else {
            Err(OidcFailure::cancelled())
        }
    }
}
