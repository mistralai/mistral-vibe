//! Applying the answers of the session and runtime reads.

use std::sync::Arc;

use super::adopt::adopt;
use super::gate::{release, replay, take_held, take_set_aside};
use super::read::{read_runtime, start_read};
use super::{catch_up, Event, Gate, MAX_READS};
use crate::app::App;
use crate::server::{Client, PublicSessionState};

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
                *set_aside = Some((read, state));
            }
            catch_up(app, client);
        }
        Ok(state) => {
            adopt(app, client, &state, read);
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
            if let Some((read, state)) = take_set_aside(app, &session_id) {
                adopt(app, client, &state, read);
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
