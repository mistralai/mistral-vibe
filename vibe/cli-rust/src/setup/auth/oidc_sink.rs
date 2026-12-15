//! Event sinks, attempt guard, and cancellation handle for OIDC sign-in tasks.

use std::sync::Arc;
use std::time::Duration;

use serde::Deserialize;
use serde_json::json;
use tokio::sync::{mpsc, oneshot};
use tokio::time::timeout;

use super::oidc::SETUP_OIDC_CANCEL;
use super::rpc::SetupError;
use super::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use crate::server::{CliAuthMechanism, Client};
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
    #[serde(default)]
    pub error_type: Option<String>,
    #[serde(default)]
    pub error_reason: Option<String>,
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
    #[serde(default)]
    pub shell_api_key_preserved: bool,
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

    pub(super) fn from_setup_error(error: SetupError) -> Self {
        match error {
            SetupError::Unavailable => Self {
                message: "This app-server does not support OIDC sign-in.".into(),
                error_type: Some("client_error".into()),
                error_reason: Some("unavailable".into()),
            },
            SetupError::Failed(message) => Self {
                message,
                error_type: Some("client_error".into()),
                error_reason: Some("rpc_error".into()),
            },
        }
    }

    pub(super) fn expired(is_device_flow: bool) -> Self {
        Self {
            message: if is_device_flow {
                "Device sign-in expired.".to_owned()
            } else {
                "Browser sign-in expired.".to_owned()
            },
            error_type: Some("unexpected_error".into()),
            error_reason: Some(if is_device_flow {
                "timeout".into()
            } else {
                "browser_timeout".into()
            }),
        }
    }

    pub(super) fn cancelled() -> Self {
        Self {
            message: "Sign-in cancelled.".to_owned(),
            error_type: Some("cancelled".into()),
            error_reason: Some("cancelled".into()),
        }
    }
}

pub(super) struct PollCompletion {
    pub cli_auth_mechanism: Option<CliAuthMechanism>,
    pub stored_api_key_removal: Option<StoredApiKeyRemoval>,
    pub shell_api_key_preserved: bool,
}

impl From<CancelCompletion> for PollCompletion {
    fn from(value: CancelCompletion) -> Self {
        Self {
            cli_auth_mechanism: Some(value.cli_auth_mechanism),
            stored_api_key_removal: value.stored_api_key_removal,
            shell_api_key_preserved: value.shell_api_key_preserved,
        }
    }
}

pub(super) struct CancelCompletion {
    pub cli_auth_mechanism: CliAuthMechanism,
    pub stored_api_key_removal: Option<StoredApiKeyRemoval>,
    pub shell_api_key_preserved: bool,
}

/// Dropping this handle cancels the in-flight OIDC migration attempt on the server.
pub struct OidcCancel(pub(super) Option<oneshot::Sender<Work>>);

impl Drop for OidcCancel {
    fn drop(&mut self) {
        if let Some(cancel) = self.0.take() {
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
    pub async fn cancel_and_check(&mut self, busy: &mut Option<Work>) -> Option<CancelCompletion> {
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
        parse_cancel_completion(&value)
    }

    /// Bounded variant for error paths: returns after `CLEANUP_TIMEOUT` so UI errors surface, while finishing any late rebind in the background.
    pub async fn cancel_and_check_bounded(
        &mut self,
        busy: &mut Option<Work>,
        tx: EventSink,
    ) -> Option<CancelCompletion> {
        let id = self.id.take()?;
        let mut reply = self
            .client
            .send_now(SETUP_OIDC_CANCEL, json!({"attemptId": id}))
            .ok()?;
        match timeout(CLEANUP_TIMEOUT, &mut reply).await {
            Ok(res) => parse_cancel_completion(&res.ok()?.ok()?),
            Err(_) => {
                busy.take();
                crate::work::spawn_daemon(async move {
                    if let Ok(Ok(value)) = reply.await {
                        if let Some(done) = parse_cancel_completion(&value) {
                            let _ = tx
                                .send(SignInEvent::OidcCompleted {
                                    cli_auth_mechanism: Some(done.cli_auth_mechanism),
                                    stored_api_key_removal: done.stored_api_key_removal,
                                    shell_api_key_preserved: done.shell_api_key_preserved,
                                })
                                .await;
                        }
                    }
                });
                None
            }
        }
    }
}

fn parse_cancel_completion(value: &serde_json::Value) -> Option<CancelCompletion> {
    let cli_auth_mechanism = value
        .get("cliAuthMechanism")
        .and_then(serde_json::Value::as_str)
        .and_then(CliAuthMechanism::from_wire)?;
    let stored_api_key_removal = value
        .get("storedApiKeyRemoval")
        .and_then(serde_json::Value::as_str)
        .and_then(StoredApiKeyRemoval::from_wire);
    let shell_api_key_preserved = value
        .get("shellApiKeyPreserved")
        .and_then(serde_json::Value::as_bool)
        .unwrap_or(false);
    Some(CancelCompletion {
        cli_auth_mechanism,
        stored_api_key_removal,
        shell_api_key_preserved,
    })
}

impl Drop for Attempt {
    fn drop(&mut self) {
        if let Some(id) = self.id.take() {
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
}

#[derive(Clone)]
pub(super) enum EventSink {
    Wizard(mpsc::Sender<SignInEvent>),
    Migration {
        tx: crate::ui_event::Sender,
        generation: u64,
    },
}

impl EventSink {
    pub(super) async fn send_completed(&self, done: PollCompletion) -> Result<(), OidcFailure> {
        self.send(SignInEvent::OidcCompleted {
            cli_auth_mechanism: done.cli_auth_mechanism,
            stored_api_key_removal: done.stored_api_key_removal,
            shell_api_key_preserved: done.shell_api_key_preserved,
        })
        .await
    }

    pub(super) async fn send(&self, event: SignInEvent) -> Result<(), OidcFailure> {
        match self {
            Self::Wizard(tx) => tx.send(event).await.map_err(|_| OidcFailure::cancelled()),
            Self::Migration { tx, generation } => tx
                .send(crate::ui_event::UiEvent::OidcMigration(
                    crate::oidc_migration::Event {
                        generation: *generation,
                        event,
                    },
                ))
                .await
                .map_err(|_| OidcFailure::cancelled()),
        }
    }
}
