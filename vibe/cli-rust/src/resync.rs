//! `connection/resync`: the shared server stopped forwarding this connection's notifications while
//! it was not reading (Ctrl-Z, a frozen terminal), then caught up. Read the held session again and
//! keep its events aside until the read answers (the answer comes on its own channel, so events
//! sent after it may arrive first), then drop the ones the read covers: ids at or below its
//! `eventId`. The notification stream keeps draining meanwhile, and a read that does not answer
//! in time counts as a failed one.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use serde::Deserialize;
use serde_json::json;

use crate::app::{App, Status};
use crate::server::{
    method, notification, Client, Notification, PublicSessionState, PublicTurn, HISTORY_LIMIT,
};
use crate::session_state::{self, Adopt};

/// Failed reads tried before giving up on catching up.
const MAX_READS: u8 = 2;
/// How long one read may take before it counts as failed.
pub const READ_TIMEOUT: Duration = Duration::from_secs(10);
/// Events kept aside behind one read. Past either cap they are let go, the read's answer is set
/// aside, and the session is read once more (that read, sent after them, covers them).
pub const MAX_HELD: usize = 4096;
/// The same bytes cap as the reader's backlog, counted on each event's params.
pub const MAX_HELD_BYTES: usize = crate::server::reader::BACKLOG_MAX_BYTES;

/// Numbers each read, so the answer to one a later resync replaced is left alone.
static READS: AtomicU64 = AtomicU64::new(0);

/// Where this client is in catching up with its held session.
#[derive(Debug, Default)]
pub enum Gate {
    #[default]
    Idle,
    /// A resync came during startup or a `/clear`: run it once the session is ready
    /// or the clear settled.
    Deferred,
    /// Read number `read` of `session_id` is in flight; session events wait in `held`, in order.
    /// `lossy` once events were let go past the caps: the read's answer, older than them, is set
    /// aside and the session is read again.
    Reading {
        session_id: String,
        attempt: u8,
        read: u64,
        held: Held,
        lossy: bool,
        /// The answer of an earlier read of this session that was lossy: adopted only if no later
        /// read lands.
        set_aside: Option<Box<PublicSessionState>>,
    },
    /// The read answered at `event_id`: that session's events up to it are already in.
    Caught { session_id: String, event_id: u64 },
}

/// Session events kept aside while a read is in flight, in order, with their size.
#[derive(Clone, Debug, Default)]
pub struct Held {
    events: Vec<Notification>,
    bytes: usize,
}

/// The read's answer, back on the main thread.
pub enum Event {
    Read {
        session_id: String,
        read: u64,
        state: Result<Box<PublicSessionState>, String>,
    },
    /// The session's runtime: the `runtime/updated` notifications were dropped with the rest.
    Runtime {
        session_id: String,
        generation: u64,
        /// The stats generation when the read was sent.
        stats: u64,
        /// 1 for the first read, 2 for the one sent again after it failed.
        attempt: u8,
        runtime: serde_json::Value,
    },
}

/// Notifications that belong to a session's event stream, numbered by the session's own
/// `eventId`: a read covers those up to its own.
const SESSION_EVENTS: &[&str] = &[
    notification::SESSION_SNAPSHOT,
    notification::SESSION_UPDATED,
    notification::HISTORY_ENTRY_ADDED,
    notification::HISTORY_ENTRY_UPDATED,
    notification::TURN_STARTED,
    notification::TURN_COMPLETED,
    notification::TURN_QUEUE_UPDATED,
    notification::SESSION_STATS_UPDATED,
    notification::SESSION_COMPACTED,
    notification::SESSION_CONTEXT_CLEARED,
    notification::CHILD_SESSION_UPDATED,
];

/// Session notifications numbered apart from the session's events: they wait for the read like
/// the others, then apply whatever their id (each one inserts or replaces its artifact).
const UNSEQUENCED_EVENTS: &[&str] = &[
    notification::ARTIFACTS_CREATED,
    notification::ARTIFACTS_UPDATED,
    notification::ARTIFACTS_DISMISSED,
];

/// The server caught up after dropping notifications: renew the lease watch, read the held
/// session again.
pub fn on_resync(app: &mut App, client: &Arc<Client>) {
    app.older_history.forget_refusal();
    // Lease updates apply before the session exists (the startup picker), so renew it first.
    crate::sessions_page::leases::resubscribe(app, client);
    if matches!(app.session.status, Status::Starting) {
        tracing::debug!("connection/resync during startup; resyncing once ready");
        app.session.resync = Gate::Deferred;
        return;
    }
    // The screen shows a session `/clear` has not settled yet: read once it has.
    if crate::commands::clear::in_flight(app) {
        tracing::debug!("connection/resync during a /clear; resyncing once it settles");
        app.session.resync = Gate::Deferred;
        return;
    }
    catch_up(app, client);
}

/// Whether a session read is in flight, with the session events it covers held.
pub fn reading(app: &App) -> bool {
    matches!(app.session.resync, Gate::Reading { .. })
}

/// Read the current session again, its events held until the read lands, without
/// the connection-level renewals `on_resync` also runs; it covers a resync deferred meanwhile.
pub fn read_session_again(app: &mut App, client: &Arc<Client>) {
    app.session.resync = Gate::Idle;
    catch_up(app, client);
}

/// A resync deferred during startup or a `/clear`, run once the session is ready
/// or the clear settled.
pub fn run_deferred(app: &mut App, client: &Arc<Client>) {
    if matches!(app.session.resync, Gate::Deferred) {
        app.session.resync = Gate::Idle;
        catch_up(app, client);
    }
}

fn catch_up(app: &mut App, client: &Arc<Client>) {
    // Without a UI channel the read's answer would never land, and the gate never lift.
    let Some(session_id) = app
        .session
        .session_id
        .clone()
        .filter(|_| app.events.is_some())
    else {
        tracing::debug!("connection/resync with no session to read");
        release(app, client);
        return;
    };
    tracing::debug!(session_id, "connection/resync; reading the session again");
    start_read(app, client, session_id, 1);
    crate::artifacts::fetch(app, client);
}

/// Read the runtime again (config, stats, context window); it applies whenever it lands, like a
/// `runtime/updated`. Sent once the session read landed or was given up: a `session/statsUpdated`
/// that read covers is dropped, and this answer, read after it, carries its meter. A failed read
/// is sent once more: the config changes the dropped `runtime/updated` carried come only from it.
fn read_runtime(app: &mut App, client: &Arc<Client>, session_id: String, attempt: u8) {
    let generation = runtime_changed(app);
    let stats = app.session.stats_generation;
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let params = json!({"sessionId": session_id});
        let answer =
            tokio::time::timeout(READ_TIMEOUT, client.request(method::RUNTIME_READ, params));
        let runtime = match answer.await {
            Ok(Ok(runtime)) => runtime,
            Ok(Err(error)) => {
                tracing::debug!(
                    error = format!("{error:#}"),
                    "runtime read after connection/resync failed"
                );
                serde_json::Value::Null
            }
            Err(_) => serde_json::Value::Null,
        };
        Event::Runtime {
            session_id,
            generation,
            stats,
            attempt,
            runtime,
        }
    });
}

/// A newer runtime is coming or came (`runtime/updated`): an earlier read's answer is stale.
pub fn runtime_changed(app: &mut App) -> u64 {
    app.session.runtime_generation = app.session.runtime_generation.wrapping_add(1);
    app.session.runtime_generation
}

/// What becomes of a notification while catching up.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Verdict {
    Apply,
    /// The read covers it.
    Drop,
    /// The read has not answered: it waits with the others.
    Hold,
}

/// Whether the gate took `event`: dropped as covered by the read, or kept aside until it answers.
pub fn intercept(app: &mut App, client: &Arc<Client>, event: &Notification) -> bool {
    // The user moved to another session during the read: read that one now rather than hold its
    // events until the first read answers or times out.
    if let Gate::Reading { session_id, .. } = &app.session.resync {
        if app.session.session_id.as_deref() != Some(session_id.as_str()) {
            tracing::debug!("session changed during the resync read; reading the current one");
            catch_up(app, client);
        }
    }
    match verdict(app, event) {
        Verdict::Apply => false,
        Verdict::Drop => true,
        Verdict::Hold => {
            let size = json_len(&event.params);
            let Gate::Reading { held, lossy, .. } = &mut app.session.resync else {
                return false;
            };
            if held.events.len() < MAX_HELD && held.bytes + size <= MAX_HELD_BYTES {
                held.events.push(event.clone());
                held.bytes += size;
                return true;
            }
            tracing::debug!(
                events = held.events.len(),
                bytes = held.bytes,
                "too many events behind the read after connection/resync; reading again after it"
            );
            // All sent before the read that follows this one: it covers them, and what was let go
            // before too.
            *held = Held::default();
            *lossy = true;
            true
        }
    }
}

fn verdict(app: &mut App, event: &Notification) -> Verdict {
    // Caught up with a session the user has left: the cut-off is that session's only.
    if let Gate::Caught { session_id, .. } = &app.session.resync {
        if app.session.session_id.as_deref() != Some(session_id.as_str()) {
            app.session.resync = Gate::Idle;
        }
    }
    let method = event.method.as_str();
    // A compatibility notice the read's `retrying` covers; its last value may be stale.
    if method == notification::TURN_RETRYING {
        return match app.session.resync {
            Gate::Reading { .. } | Gate::Caught { .. } => Verdict::Drop,
            Gate::Idle | Gate::Deferred => Verdict::Apply,
        };
    }
    let sequenced = SESSION_EVENTS.contains(&method);
    if !sequenced && !UNSEQUENCED_EVENTS.contains(&method) {
        return Verdict::Apply;
    }
    match &app.session.resync {
        Gate::Idle | Gate::Deferred => Verdict::Apply,
        Gate::Reading { .. } => Verdict::Hold,
        Gate::Caught { .. } if !sequenced => Verdict::Apply,
        Gate::Caught {
            session_id,
            event_id,
        } => {
            // Children have their own sequences: their open views read again instead.
            if event.params["sessionId"].as_str() != Some(session_id.as_str()) {
                return Verdict::Apply;
            }
            match event.params["eventId"].as_u64() {
                Some(id) if id <= *event_id => Verdict::Drop,
                Some(_) => {
                    app.session.resync = Gate::Idle;
                    Verdict::Apply
                }
                None => Verdict::Apply,
            }
        }
    }
}

/// Give up catching up: the events kept aside apply now, in order, and later ones as they come.
fn release(app: &mut App, client: &Arc<Client>) {
    let held = take_held(app);
    app.session.resync = Gate::Idle;
    replay(app, client, held);
}

fn take_held(app: &mut App) -> Held {
    match &mut app.session.resync {
        Gate::Reading { held, .. } => std::mem::take(held),
        _ => Held::default(),
    }
}

/// The lossy answer set aside for `session_id`, if any.
fn take_set_aside(app: &mut App, session_id: &str) -> Option<Box<PublicSessionState>> {
    match &mut app.session.resync {
        Gate::Reading {
            session_id: reading,
            set_aside,
            ..
        } if reading == session_id => set_aside.take(),
        _ => None,
    }
}

/// The size of `params` as JSON, without building the text.
fn json_len(params: &serde_json::Value) -> usize {
    struct Count(usize);
    impl std::io::Write for Count {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0 += bytes.len();
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    let mut count = Count(0);
    let _ = serde_json::to_writer(&mut count, params);
    count.0
}

/// Apply events kept aside, through the gate as it stands now.
fn replay(app: &mut App, client: &Arc<Client>, held: Held) {
    for event in held.events {
        if !crate::event_handler::apply_notification(app, client, &event) {
            tracing::debug!(
                method = event.method,
                "held session event deferred after resync"
            );
        }
    }
}

fn start_read(app: &mut App, client: &Arc<Client>, session_id: String, attempt: u8) {
    let read = READS.fetch_add(1, Ordering::Relaxed) + 1;
    // A read that replaces another keeps what the first one held, and its set-aside answer.
    let set_aside = take_set_aside(app, &session_id);
    let held = take_held(app);
    app.session.resync = Gate::Reading {
        session_id: session_id.clone(),
        attempt,
        read,
        held,
        lossy: false,
        set_aside,
    };
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        // With its turns, like a handoff: the goal follows whether the running turn is the user's.
        let params = json!({"sessionId": session_id, "history": {"limit": HISTORY_LIMIT}});
        let answer =
            tokio::time::timeout(READ_TIMEOUT, client.request(method::SESSION_READ, params));
        let state = match answer.await {
            Ok(Ok(value)) => PublicSessionState::deserialize(&value["state"])
                .map(Box::new)
                .map_err(|error| format!("invalid session state: {error}")),
            Ok(Err(error)) => Err(format!("{error:#}")),
            Err(_) => Err(format!("no answer within {}s", READ_TIMEOUT.as_secs())),
        };
        Event::Read {
            session_id,
            read,
            state,
        }
    });
}

/// A read answered.
pub fn apply_event(app: &mut App, client: &Arc<Client>, event: Event) {
    match event {
        Event::Read {
            session_id,
            read,
            state,
        } => apply_read(app, client, session_id, read, state),
        Event::Runtime {
            session_id,
            generation,
            stats,
            attempt,
            runtime,
        } => {
            // A newer runtime came or another session is shown: this answer is stale.
            if generation != app.session.runtime_generation
                || app.session.session_id.as_deref() != Some(session_id.as_str())
            {
                return;
            }
            if runtime.is_object() {
                apply_runtime(app, &runtime, stats == app.session.stats_generation);
            } else if attempt < MAX_READS {
                read_runtime(app, client, session_id, attempt + 1);
            } else {
                tracing::warn!("runtime read after connection/resync failed twice; config changes made during the pause are not shown");
            }
        }
    }
}

/// What a `runtime/updated` applies, and the context meter a `session/statsUpdated` sets, unless
/// a `session/statsUpdated` came since the read was sent (`stats_fresh` false): it is newer.
fn apply_runtime(app: &mut App, runtime: &serde_json::Value, stats_fresh: bool) {
    // The config also sets the meter's context window: a newer meter keeps its own.
    let newer_meter = (!stats_fresh).then(|| {
        (
            app.session.stats.clone(),
            app.session.tokens,
            app.subagents.main_tokens,
        )
    });
    crate::event_handler::apply_runtime_value(app, runtime);
    crate::notices::show_updated_config_warnings(app, runtime);
    if let Some((stats, tokens, main_tokens)) = newer_meter {
        app.session.stats = stats;
        app.session.tokens = tokens;
        app.subagents.main_tokens = main_tokens;
        return;
    }
    let tokens = crate::startup::read_tokens(runtime);
    // It stands for the `session/statsUpdated` events the session read covered.
    crate::event_handler::note_context_reading(app, tokens.0);
    app.subagents.main_tokens = tokens;
    if app.subagents.viewed_subagent_id.is_none() {
        app.session.tokens = tokens;
    }
}

/// The session read answered: adopt the state in place of what is shown, or try once more.
fn apply_read(
    app: &mut App,
    client: &Arc<Client>,
    session_id: String,
    read: u64,
    state: Result<Box<PublicSessionState>, String>,
) {
    let Gate::Reading {
        attempt,
        read: current,
        lossy,
        ..
    } = &app.session.resync
    else {
        return;
    };
    // A later resync started another read: this answer may predate what was dropped since.
    if *current != read {
        return;
    }
    let (attempt, lossy) = (*attempt, *lossy);
    // A `/clear` started since: adopting the replaced session would rebuild it under the new one.
    if crate::commands::clear::in_flight(app) {
        tracing::debug!("resync read landed during a /clear; reading again once it settles");
        app.session.resync = Gate::Deferred;
        return;
    }
    // The user moved to another session meanwhile: catch up with that one instead.
    if app.session.session_id.as_deref() != Some(session_id.as_str()) {
        tracing::debug!("session changed during the resync read; reading the current one");
        catch_up(app, client);
        return;
    }
    match state {
        // Older than the events let go behind it, this state would settle a take-back, `/retry`
        // or a queued `/compact` the next read may not agree with. That read covers them
        // (artifacts are listed again with it); this state and the events kept since wait behind
        // it, so they still apply if it fails.
        Ok(state) if lossy => {
            tracing::debug!(
                event_id = state.event_id,
                "events were let go behind the resync read; reading the session again"
            );
            if let Gate::Reading { set_aside, .. } = &mut app.session.resync {
                *set_aside = Some(state);
            }
            catch_up(app, client);
        }
        Ok(state) => {
            adopt(app, client, &state);
            let held = take_held(app);
            app.session.resync = Gate::Caught {
                session_id: session_id.clone(),
                event_id: state.event_id,
            };
            tracing::debug!(
                event_id = state.event_id,
                held = held.events.len(),
                "caught up after connection/resync"
            );
            replay(app, client, held);
            // After the replay: a `!` command's final entry kept beside the read reports its outcome.
            crate::program_status::shell_left_out_of_read(app);
            read_runtime(app, client, session_id, 1);
        }
        Err(error) if attempt < MAX_READS => {
            tracing::debug!(%error, "session read after connection/resync failed; retrying");
            start_read(app, client, session_id, attempt + 1);
            // Sent after the events let go past the caps, the retry covers them; artifact events
            // are not in a read, so they are listed again too.
            if lossy {
                crate::artifacts::fetch(app, client);
            }
        }
        Err(error) => {
            // Events let go past the caps (`lossy`) are not shown until the next resync or read.
            tracing::warn!(%error, lossy, "session read after connection/resync failed; events apply again");
            // The newest state there is, though older than the events let go behind it. The events
            // kept since replay past its cut-off: those it covers are already in.
            // The read that would have replaced a refused paging cursor ends: with the newest state
            // there is or with none, paging may try again.
            app.older_history.forget_refusal_once();
            if let Some(state) = take_set_aside(app, &session_id) {
                adopt(app, client, &state);
                let held = take_held(app);
                app.session.resync = Gate::Caught {
                    session_id: session_id.clone(),
                    event_id: state.event_id,
                };
                replay(app, client, held);
                crate::program_status::shell_left_out_of_read(app);
            } else {
                release(app, client);
            }
            // Artifact events are not in a read: those let go past the caps are listed again.
            if lossy {
                crate::artifacts::fetch(app, client);
            }
            read_runtime(app, client, session_id, 1);
        }
    }
}

/// The `turn/completed` or user entry that arms or drops `/retry` was dropped with the rest. A
/// turn started meanwhile drops the offer; the read's newest turn, when it ended during the pause
/// (running before it, or never seen at all), settles `/retry` as its `turn/completed` would. An
/// offer for an earlier turn goes first; one for a turn already settled stays as it is. A turn
/// Esc interrupted counts as running before the read.
fn follow_retry(
    app: &mut App,
    client: &Arc<Client>,
    newest: Option<PublicTurn>,
    unseen: bool,
    previous: Option<&str>,
    active: Option<&str>,
) {
    if active.is_some() {
        if previous != active {
            crate::commands::retry::cancel(app);
        }
        return;
    }
    let Some(turn) = newest else {
        return;
    };
    // Esc stops tracking the turn it interrupts; its dropped completion still settles it.
    let followed = previous.or(app.session.interrupted_turn.as_deref());
    if !unseen && followed != turn.id.as_deref() {
        return;
    }
    if turn.id.is_some() && app.session.resync_settled_turn == turn.id {
        return;
    }
    app.session.resync_settled_turn = turn.id.clone();
    app.session.interrupted_turn = None;
    if app.session.can_retry {
        crate::commands::retry::cancel(app);
    }
    // As on `turn/completed`: a cut-off stream continues silently within its budget.
    if crate::commands::retry::auto_continue_incomplete_stream(app, client, &turn) {
        return;
    }
    crate::event_handler::settle_turn_end(app, client, &turn);
}

/// An interrupt whose turn ended while events were dropped settles its take-back as the turn's
/// completion would have: its prompt comes back, or the marker the take-back skipped is mounted.
fn settle_take_back(
    app: &mut App,
    client: &Arc<Client>,
    newest: Option<&PublicTurn>,
    previous: Option<&str>,
    active: Option<&str>,
) {
    let still_running = active.is_some() && (previous.is_none() || previous == active);
    if !app.session.taking_back || app.session.take_back_sent || still_running {
        return;
    }
    // Esc stops tracking the turn it interrupts, so the read's newest turn is the one taken back.
    let turn_id = previous.or_else(|| newest.and_then(|turn| turn.id.as_deref()));
    let status = newest
        .filter(|turn| turn_id.is_some() && turn.id.as_deref() == turn_id)
        .and_then(PublicTurn::status);
    crate::rewind::turn_settled(app, client, turn_id, status);
}

/// Replace what is shown with `state`, and follow its turn: a turn that ended while events were
/// dropped leaves the session ready, one that started shows the loader. A `!` command whose
/// answer came before its final entry ends on the entry the read brings; one with no entry in the
/// read is settled after the events kept beside it replay.
fn adopt(app: &mut App, client: &Arc<Client>, state: &PublicSessionState) {
    let newest = state
        .turns
        .as_deref()
        .and_then(<[serde_json::Value]>::last)
        .map(crate::utils::json::read::<PublicTurn>);
    // Checked before the read replaces the rows: a turn none of them belongs to ran in the pause.
    let unseen = newest
        .as_ref()
        .and_then(|turn| turn.id.as_deref())
        .is_some_and(|id| !app.view.transcript.has_turn(id));
    let previous = app.session.active_turn_id.clone();
    // The worktree tracking below moves the shown folder itself; following compares against the
    // folder shown before the read.
    let shown_cwd = (
        app.session.cwd.clone(),
        app.session.agent_config.cwd.clone(),
    );
    session_state::adopt(app, client, state, Adopt::Resync);
    // A `session/updated` that moved the session to another folder was dropped with the rest.
    if let Some(cwd) = state.session.cwd.clone() {
        (app.session.cwd, app.session.agent_config.cwd) = shown_cwd;
        crate::cwd::follow(app, cwd);
    }
    crate::program_status::shell_history_updated(app);
    let active = state
        .session
        .status
        .as_ref()
        .and_then(|status| status.active_turn_id.as_deref());
    // A sent prompt is busy before its turn has an id: one that ran within the pause left no id.
    let busy_without_turn = active.is_none()
        && previous.is_none()
        && matches!(app.session.status, Status::Generating { .. });
    if previous.as_deref() != active || busy_without_turn {
        crate::event_handler::adopt_active_turn(app, state);
        session_state::sync_retrying_label(app, state);
    }
    settle_take_back(app, client, newest.as_ref(), previous.as_deref(), active);
    follow_retry(app, client, newest, unseen, previous.as_deref(), active);
    if let Some(title) = state.session.title.as_deref() {
        app.terminal_notifier.set_default_title(title);
    }
}
