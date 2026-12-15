//! Footer mouse: a drag selects its text, even on a button; a click on a button acts on release.

use std::sync::Arc;

use crossterm::event::{MouseButton, MouseEvent, MouseEventKind};

use crate::app::App;
use crate::selection;
use crate::server::Client;
use crate::ui::bottom_bar::{link_at, tokens_at, BarLinkAction};

pub(super) fn event(app: &mut App, client: &Arc<Client>, event: MouseEvent) {
    let at = (event.column, event.row);
    match event.kind {
        MouseEventKind::Down(MouseButton::Left) => {
            // Honor a copy armed by the previous release before this press drops
            // it; the text was cached at paint time, so no buffer is read.
            crate::ui::bottom_bar::honor_pending_copy(app);
            app.overlays.notice = None;
            selection::bottom_bar::press(app, at);
        }
        MouseEventKind::Drag(MouseButton::Left) => selection::bottom_bar::drag(app, at),
        MouseEventKind::Up(MouseButton::Left) => {
            // The press cell is cleared by release; read it first. A word or row click, or a longer drag, selects instead.
            let pressed = app.selection.press;
            let click = super::clicked(app, at);
            selection::release(app);
            if let Some(press) = pressed.filter(|_| click) {
                self::click(app, client, press, at);
            }
        }
        _ => {}
    }
}

/// A press and release on one button: it acts, and drops the bottom-bar selection the press started.
fn click(app: &mut App, client: &Arc<Client>, press: (u16, u16), at: (u16, u16)) {
    let action = link_at(app, at)
        .filter(|link| link.area.contains(press.into()))
        .map(|link| link.action.clone());
    let gauge = tokens_at(app, press) && tokens_at(app, at);
    // A click that acts ends the chain, so the next click acts again instead of selecting a word.
    if action.is_some() || gauge {
        app.selection.bottom_bar = None;
        app.selection.chain = Default::default();
    }
    match action {
        // The path copies whole; the sessions button opens Sessions like Left.
        Some(BarLinkAction::CopyPath(path)) => crate::ui::notice::copied(app, &path),
        Some(BarLinkAction::OpenSessions) => {
            crate::sessions_page::open(app, client, crate::sessions_page::Trigger::Footer);
            // A session switch in flight keeps the page shut: nothing to record.
            if app.sessions_page.open {
                crate::telemetry::slash_command_clicked(app, "/sessions", "footer");
            }
        }
        None => {}
    }
    // The context gauge toggles `/context`, a side-channel read that also works while a turn generates.
    if !gauge {
        return;
    }
    if app.context_app.open {
        crate::context_app::close(app);
    } else {
        crate::context_app::open(app, client);
        crate::telemetry::slash_command_clicked(app, "/context", "footer");
    }
}
