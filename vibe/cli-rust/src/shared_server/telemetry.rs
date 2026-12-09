//! The connection event, sent once the session exists, with the working sessions when shared.

use super::hello::SharedSession;
use super::outcome::EVENT;
use crate::app::App;

#[cfg(unix)]
/// How long the hello `status` for `working_sessions` may take; the event goes without it after.
const STATUS_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(3);

/// Send `vibe.shared_app_server.connection.done` for this launch, once.
pub fn record(app: &mut App) {
    let Some(launch) = app.session.shared_launch.take() else {
        return;
    };
    let Some(socket) = launch.socket else {
        crate::telemetry::record(app, EVENT, launch.report.properties(None));
        return;
    };
    let tx = app.telemetry_tx.clone();
    crate::work::spawn_daemon(async move {
        let working = working_sessions(&socket, &launch.build).await;
        crate::telemetry::enqueue(tx.as_ref(), EVENT, launch.report.properties(working));
    });
}

#[cfg(unix)]
async fn working_sessions(socket: &std::path::Path, build: &str) -> Option<u64> {
    let answer = tokio::time::timeout(STATUS_TIMEOUT, super::attempt::status(socket, build))
        .await
        .ok()??;
    Some(count_working(&answer.sessions))
}

#[cfg(not(unix))]
async fn working_sessions(_socket: &std::path::Path, _build: &str) -> Option<u64> {
    None
}

/// Sessions in a turn: `working` or `waiting_for_user`.
pub fn count_working(sessions: &[SharedSession]) -> u64 {
    sessions
        .iter()
        .filter(|session| matches!(session.state.as_str(), "working" | "waiting_for_user"))
        .count() as u64
}
