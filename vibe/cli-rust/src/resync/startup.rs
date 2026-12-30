//! The startup fence: session events wait for the handshake's state.

use std::sync::Arc;

use super::gate::{json_len, replay};
use super::{catch_up, Gate, Held};
use crate::app::App;
use crate::server::{Client, Notification, PublicSessionState};

/// The handshake's `state` is in: the events kept since startup replay past its `eventId`, after
/// the worktree wait's `absorbed` ones, which came first. A resync or events let go meanwhile read
/// the session again, the events waiting behind that read.
pub fn started(
    app: &mut App,
    client: &Arc<Client>,
    state: &PublicSessionState,
    absorbed: Vec<Notification>,
) {
    let mut events = Held::default();
    for event in absorbed {
        events.bytes += json_len(&event.params);
        events.events.push((event, false));
    }
    let Gate::Starting { held, resync } = &mut app.session.resync else {
        return replay(app, client, events);
    };
    let resync = *resync;
    let held = std::mem::take(held);
    events.events.extend(held.events);
    events.bytes += held.bytes;
    if resync {
        app.session.resync = Gate::Starting {
            held: events,
            resync,
        };
        return catch_up(app, client);
    }
    app.session.resync = Gate::Caught {
        session_id: state.session.id.clone(),
        event_id: state.event_id,
    };
    tracing::debug!(
        event_id = state.event_id,
        held = events.events.len(),
        "session state adopted at startup"
    );
    replay(app, client, events);
}
