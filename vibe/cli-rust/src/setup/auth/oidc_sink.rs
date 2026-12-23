//! OIDC wire response structs, failure classification, and event sinks.

use std::sync::{Arc, Mutex, PoisonError, Weak};

use serde::Deserialize;
use tokio::sync::mpsc;

use super::oidc_cancel::CancelCompletion;
use super::rpc::{into_setup_error, SetupError};
use super::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use crate::server::{CliAuthMechanism, RpcError};
use crate::ui_event::{Sender as UiSender, UiEvent};

pub const CANCEL_TIMEOUT_REASON: &str = "cancel_timeout";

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

    pub(super) fn from_start_rpc_error(error: RpcError) -> Self {
        let invalid =
            error.code.as_str() == Some("invalid_params") || error.code.as_i64() == Some(-32602);
        if invalid && !error.message.is_empty() {
            Self::from_setup_error(SetupError::Failed(error.message))
        } else {
            Self::from_setup_error(into_setup_error(error))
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

    pub(super) fn previous_cancel_timed_out() -> Self {
        Self::new(
            "Previous sign-in took too long to cancel. Please try again.",
            "client_error",
            CANCEL_TIMEOUT_REASON,
        )
    }
}

#[derive(Clone)]
pub(super) struct PollCompletion {
    pub cli_auth_mechanism: Option<CliAuthMechanism>,
    pub stored_api_key_removal: Option<StoredApiKeyRemoval>,
    pub shell_api_key_preserved: bool,
    pub storage_notice: Option<String>,
}

impl PollCompletion {
    pub(super) fn into_event(self) -> SignInEvent {
        SignInEvent::OidcCompleted {
            cli_auth_mechanism: self.cli_auth_mechanism,
            stored_api_key_removal: self.stored_api_key_removal,
            shell_api_key_preserved: self.shell_api_key_preserved,
            storage_notice: self.storage_notice,
        }
    }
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

struct LateSinkState {
    sink: EventSink,
    id: u64,
}

/// Shared late-completion target redirected across flow switches so slow cancels still reconcile.
#[derive(Clone)]
pub(super) struct LateSink(Arc<Mutex<LateSinkState>>);

/// Weak handle kept in `OidcDone` so idle handles never keep wizard channels open.
pub(super) struct LateSinkHandle(Weak<Mutex<LateSinkState>>);

impl LateSink {
    pub(super) fn new(sink: EventSink) -> (Self, u64) {
        (Self(Arc::new(Mutex::new(LateSinkState { sink, id: 0 }))), 0)
    }

    pub(super) fn handle(&self) -> LateSinkHandle {
        LateSinkHandle(Arc::downgrade(&self.0))
    }

    pub(super) fn was_redirected_since(&self, id: u64) -> bool {
        self.0.lock().unwrap_or_else(PoisonError::into_inner).id != id
    }

    fn current(&self) -> EventSink {
        self.0
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .sink
            .clone()
    }

    pub(super) async fn send(&self, event: SignInEvent) -> Result<(), OidcFailure> {
        self.current().send(event).await
    }

    pub(super) async fn send_completed(&self, done: PollCompletion) -> Result<(), OidcFailure> {
        self.current().send_completed(done).await
    }
}

impl LateSinkHandle {
    /// Redirect the live late-completion sink if still active, or create a fresh one.
    pub(super) fn redirect_or_new(&self, sink: EventSink) -> (LateSink, u64) {
        if let Some(shared) = self.0.upgrade() {
            let mut state = shared.lock().unwrap_or_else(PoisonError::into_inner);
            state.sink = sink;
            state.id = state.id.wrapping_add(1);
            let id = state.id;
            drop(state);
            return (LateSink(shared), id);
        }
        LateSink::new(sink)
    }
}
