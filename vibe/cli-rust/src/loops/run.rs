//! `r` and `p` in the `/loop` manager: run the highlighted loop now (once the session is idle; it keeps its schedule), or pause or resume it.

use std::sync::Arc;

use serde_json::json;

use super::{replace, request, selected, Event};
use crate::app::App;
use crate::server::{method, Client, ScheduledLoop};

/// Ask the server to make the highlighted loop due now.
pub fn run(app: &mut App, client: &Arc<Client>) {
    send(app, client, method::LOOPS_RUN, "run");
}

/// Pause the highlighted loop, or resume it when paused.
pub fn toggle_pause(app: &mut App, client: &Arc<Client>) {
    match selected(app).map(|scheduled| scheduled.paused) {
        Some(true) => send(app, client, method::LOOPS_RESUME, "resume"),
        Some(false) => send(app, client, method::LOOPS_PAUSE, "pause"),
        None => {}
    }
}

fn send(app: &mut App, client: &Arc<Client>, method: &'static str, verb: &'static str) {
    let (Some(session_id), Some(scheduled)) = (app.session.session_id.clone(), selected(app))
    else {
        return;
    };
    if app.loops.running.is_some() {
        return;
    }
    let id = scheduled.id.clone();
    app.loops.error = None;
    let params = json!({"sessionId": session_id, "loopId": id.clone()});
    let sent = request(app, client, method, params, move |result| {
        let result = result.and_then(|value| {
            serde_json::from_value(value["loop"].clone()).map_err(|error| error.to_string())
        });
        Event::Ran {
            session_id,
            verb,
            result,
        }
    });
    if sent {
        app.loops.running = Some(id);
    }
}

/// Show the loop as the server changed it, or why it could not.
pub(super) fn ran(app: &mut App, verb: &str, result: Result<ScheduledLoop, String>) {
    app.loops.running = None;
    match result {
        Err(error) => app.loops.error = Some(format!("Failed to {verb} loop: {error}")),
        Ok(changed) => {
            let loops = app.session.loops.iter().cloned();
            let loops = loops.map(|scheduled| match scheduled.id == changed.id {
                true => changed.clone(),
                false => scheduled,
            });
            replace(app, loops.collect());
        }
    }
}
