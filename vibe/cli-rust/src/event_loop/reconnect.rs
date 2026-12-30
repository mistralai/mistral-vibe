//! The steady loop's side of reconnecting to the shared app server: the status line, the take-over
//! of the new connection, and the notices.

pub mod watch;

use std::sync::Arc;
use std::time::Duration;

use futures::future::RemoteHandle;
use futures::FutureExt;
use tokio::sync::mpsc;

use crate::app::{App, Status};
use crate::clock;
use crate::server::{Client, Launch, Notification};
use crate::shared_server::heartbeat;
use crate::shared_server::reconnect::{dial, drive, wants, window, Landed, Progress, RealPacer};
use crate::transcript::local;

/// The reconnect in flight: its progress, and the task, cancelled when dropped.
pub struct Running {
    pub progress: mpsc::Receiver<Progress<Landed>>,
    _task: RemoteHandle<()>,
}

/// The notice when the server died and the CLI reconnects.
pub const RECONNECTING: &str =
    "The app server stopped unexpectedly. Reconnecting to resume this session.";
/// The status row once the session is back.
pub const RECONNECTED: &str = "Reconnected to the app server and resumed this session.";
/// Added when a turn was running as the server died.
pub const TURN_INTERRUPTED: &str =
    "The turn that was running was interrupted: check its last steps before you continue.";
/// Added when an approval or a question was open as the server died.
pub const CALLBACKS_LOST: &str =
    "The approval or question that was open was lost with the app server.";

/// Whether this loss of the connection reconnects: a crash of the shared server under a saved
/// session.
pub fn should_start(app: &mut App, crashed: bool, closing: Option<&str>) -> bool {
    let resumable = app.session.session_id.is_some()
        && app.session.session_log_enabled
        && app.session.session_persisted;
    wants(app.reconnect.target.is_some(), crashed, closing, resumable)
}

/// The reason given up with when a loss comes after the window ran out.
pub const WINDOW_SPENT: &str = "the app server did not stay up long enough to reconnect again";

/// Reconnect a session `should_start` accepted; `None` once its window is spent, after the
/// notice that it gave up. The notifications of the lost connection, held back or still queued,
/// go with it.
fn start(app: &mut App, launch: &Launch, lost: Lost<'_>) -> Option<Running> {
    *lost.deferred = None;
    *lost.notifications = mpsc::channel(1).1;
    let now = clock::real_now();
    let deadline = app
        .reconnect
        .deadline(now, window(heartbeat::stuck_after_here()));
    let (Some(deadline), Some(target), Some(session_id)) = (
        deadline,
        app.reconnect.target.clone(),
        app.session.session_id.clone(),
    ) else {
        gave_up(app, WINDOW_SPENT);
        return None;
    };
    let cwd = app.session.cwd.clone().unwrap_or_default();
    let config = app.session.agent_config.clone();
    let launch = launch.clone();
    begin(app, 1, deadline.saturating_duration_since(now));
    let (tx, progress) = mpsc::channel(4);
    let (task, handle) = drive(deadline, tx, RealPacer, move |_| {
        let (launch, target, cwd, session_id, config) = (
            launch.clone(),
            target.clone(),
            cwd.clone(),
            session_id.clone(),
            config.clone(),
        );
        async move { dial(&launch, &target, &cwd, &session_id, &config).await }
    })
    .remote_handle();
    crate::work::spawn_daemon(task);
    Some(Running {
        progress,
        _task: handle,
    })
}

pub struct Lost<'a> {
    pub deferred: &'a mut Option<Notification>,
    pub notifications: &'a mut mpsc::Receiver<Notification>,
}

/// The server answers nothing and no longer touches its endpoint: drop the connection and
/// reconnect as after a crash. A session that cannot reconnect keeps the connection and the row
/// saying the server has not answered.
pub async fn on_stuck(
    app: &mut App,
    client: &Client,
    launch: &Launch,
    lost: Lost<'_>,
) -> Option<Running> {
    if !should_start(app, true, None) {
        return None;
    }
    let running = start(app, launch, lost);
    tracing::warn!(
        reconnecting = running.is_some(),
        "the shared app server is stuck; dropping its connection"
    );
    client.close_stdin().await;
    running
}

/// The connection ended: start reconnecting, or show why it closed; whether to redraw.
pub fn on_close(
    app: &mut App,
    client: &Client,
    launch: &Launch,
    crashed: bool,
    lost: Lost<'_>,
) -> (Option<Running>, bool) {
    let closing = client.closing_reason();
    if !should_start(app, crashed, closing.as_deref()) {
        return (
            None,
            super::notifications::surface_server_close(app, crashed),
        );
    }
    (start(app, launch, lost), true)
}

/// Apply one step of the reconnect; whether it landed and the new connection was taken over.
pub fn step(
    app: &mut App,
    progress: Progress<Landed>,
    client: &mut Arc<Client>,
    notifications: &mut mpsc::Receiver<crate::server::Notification>,
    crash_rx: &mut tokio::sync::watch::Receiver<bool>,
) -> bool {
    let Some(landed) = advance(app, progress) else {
        return false;
    };
    take_over(app, landed, client, notifications, crash_rx);
    true
}

/// Take the new connection over, then put the session back on it.
pub fn take_over(
    app: &mut App,
    landed: Landed,
    client: &mut Arc<Client>,
    notifications: &mut mpsc::Receiver<crate::server::Notification>,
    crash_rx: &mut tokio::sync::watch::Receiver<bool>,
) {
    *client = landed.client;
    app.credential_client = Some(client.clone());
    *notifications = landed.notifications;
    *crash_rx = landed.crash_rx;
    resumed(app, client);
}

/// The server is gone: the session goes inert behind a "Reconnecting" line until it comes back,
/// and the approvals and questions it sent are dropped, since no answer can reach them now.
pub fn begin(app: &mut App, attempt: u32, left: Duration) {
    app.server_closed = true;
    app.reconnect.interrupted = Some(app.session.status);
    watch::clear(app);
    crate::program_status::reset_shell(app);
    let questions = crate::question_app::dismiss_sessions(app, |_| true);
    let approvals = crate::approval::dismiss_sessions(app, |_| true);
    app.view.loading.end_action_required();
    app.set_status(Status::Failed);
    let text = match questions || approvals {
        true => format!("{RECONNECTING}\n{CALLBACKS_LOST}"),
        false => RECONNECTING.to_owned(),
    };
    let id = format!("rs-server-reconnecting-{}", app.view.transcript.revision());
    local::add_notice(&mut app.view.transcript, &id, &text);
    app.begin_command_loading(&label(attempt, left));
}

/// Apply one step of the reconnect; the new connection when it landed.
pub fn advance(app: &mut App, progress: Progress<Landed>) -> Option<Landed> {
    match progress {
        Progress::Attempt { attempt, left } => {
            app.view.loading.set_label(&label(attempt, left));
            None
        }
        Progress::Landed { landed, .. } => {
            app.reconnect.landed(clock::real_now());
            if let Some(target) = app.reconnect.target.as_mut() {
                target.endpoint = landed.endpoint.clone();
            }
            Some(*landed)
        }
        Progress::GaveUp(reason) => {
            gave_up(app, &reason);
            None
        }
    }
}

/// No attempt worked: the crash notice, and the command that resumes the session later.
pub fn gave_up(app: &mut App, reason: &str) {
    app.reconnect.exhausted();
    app.reconnect.interrupted = None;
    app.view.command_loading = false;
    super::notifications::surface_server_close(app, true);
    if let Some(id) = app.session.session_id.clone() {
        let text = format!(
            "Could not reconnect to the app server: {reason}\nTo continue this session, run: vibe --resume {id}"
        );
        let row = format!(
            "rs-server-reconnect-failed-{}",
            app.view.transcript.revision()
        );
        local::add_notice(&mut app.view.transcript, &row, &text);
        app.exit_message = Some(format!("To continue this session, run: vibe --resume {id}"));
    }
}

/// The session was resumed on `client`: put back what it was doing and read it again, as after a
/// `connection/resync`, so the turn it ran or lost shows as the server now has it.
pub fn resumed(app: &mut App, client: &Arc<Client>) {
    app.server_closed = false;
    app.session.startup_error = None;
    app.view.command_loading = false;
    let interrupted = app.reconnect.interrupted.take();
    let was_running = matches!(interrupted, Some(Status::Generating { .. }));
    app.set_status(match interrupted {
        Some(status @ Status::Generating { .. }) => status,
        _ => Status::Ready,
    });
    crate::resync::on_resync(app, client);
    let text = match was_running {
        true => format!("{RECONNECTED} {TURN_INTERRUPTED}"),
        false => RECONNECTED.to_owned(),
    };
    let id = format!("rs-server-reconnected-{}", app.view.transcript.revision());
    local::add_command_status(&mut app.view.transcript, &id, &text);
}

/// The status line while attempt `attempt` runs, `left` before the CLI gives up.
pub fn label(attempt: u32, left: Duration) -> String {
    let left = left.as_secs();
    format!("Reconnecting to the app server (attempt {attempt}, {left}s left)")
}
