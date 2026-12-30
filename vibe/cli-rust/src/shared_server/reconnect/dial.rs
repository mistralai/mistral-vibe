//! One reconnect attempt: elect or start a shared server, then attach the session there the way
//! startup does, a warm-up `session/start` and the `session/resume` that rebinds it.

use std::sync::Arc;

use tokio::sync::{mpsc, watch};

use super::{classify, classify_connect, classify_start, Failure, Target};
use crate::cli::{StartModel, StartupResume};
use crate::server::{method, AgentConfig, Client, Launch, Notification};
use crate::shared_server::endpoint::SharedEndpoint;

/// A new connection with the session resumed on it, as the event loop takes it over.
pub struct Landed {
    pub client: Arc<Client>,
    pub notifications: mpsc::Receiver<Notification>,
    pub crash_rx: watch::Receiver<bool>,
    pub endpoint: Option<SharedEndpoint>,
}

impl std::fmt::Debug for Landed {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("Landed")
    }
}

/// Connect to the shared server of `target` from `cwd` (the election starts one when none
/// answers) and resume `session_id` there with `config`. The warm-up start drops `worktree`:
/// the session already has its own, and a start that names one would create another.
pub async fn dial(
    launch: &Launch,
    target: &Target,
    cwd: &str,
    session_id: &str,
    config: &AgentConfig,
) -> Result<Landed, Failure> {
    let attempted = crate::shared_server::connect(launch, &target.build, cwd).await;
    let Some(connection) = attempted.connection else {
        return Err(classify_connect(&attempted.report.outcome));
    };
    let client = Arc::new(connection.client);
    let closes = client.close_on_drop();
    let warm_up = AgentConfig {
        worktree: None,
        ..config.clone()
    };
    let resume = StartupResume::ById(session_id.to_owned());
    let started =
        crate::startup::start_session(&client, warm_up, &resume, &StartModel::default()).await;
    if let Err(error) = started {
        return Err(classify_start(error));
    }
    let params = crate::startup::resume_params(session_id, config);
    if let Err(error) = client.request(method::SESSION_RESUME, params).await {
        return Err(classify(&error));
    }
    closes.keep();
    Ok(Landed {
        client,
        notifications: connection.notifications,
        crash_rx: connection.crash_rx,
        endpoint: attempted.endpoint,
    })
}
