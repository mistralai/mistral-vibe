//! `/config` clicks: the search field, the settings rows, the sidebar groups and the editor's choices.

use std::sync::Arc;

use crossterm::event::{MouseButton, MouseEvent, MouseEventKind};
use tokio::sync::mpsc;

use super::{edit_selected, open_group, pane, Loaded, Pane};
use crate::app::App;
use crate::option_list::Click;
use crate::search_field::{self, Press};
use crate::server::Client;

/// A click on a choice of the open editor picks it and saves.
pub fn handle_editor_mouse(
    app: &mut App,
    client: &Arc<Client>,
    tx: &mpsc::Sender<Loaded>,
    event: MouseEvent,
) {
    match event.kind {
        MouseEventKind::Down(MouseButton::Left) | MouseEventKind::Up(MouseButton::Left)
            if crate::config_edit::mouse(app, event) =>
        {
            crate::config_edit::commit(app, client, tx)
        }
        _ => {}
    }
}

/// While editing, a completed click on another setting highlights it, leaving an unchanged draft; a changed one stays open.
fn click_while_editing(app: &mut App, event: MouseEvent) {
    let edited = app.config_screen.list.selected();
    let Some(click) = app.config_screen.list.mouse(event) else {
        return;
    };
    let (Click::Highlight(index) | Click::Confirm(index)) = click;
    if index == edited {
        return;
    }
    match crate::config_edit::leave(app) {
        true => app.config_screen.list.select(index),
        false => app.config_screen.list.select(edited),
    }
}

pub fn handle_mouse(
    app: &mut App,
    _client: &Arc<Client>,
    _tx: &mpsc::Sender<Loaded>,
    event: MouseEvent,
) {
    if app.config_screen.edit.is_some() {
        click_while_editing(app, event);
        return;
    }
    let index = app.config_screen.list.index_at((event.column, event.row));
    match search_field::press(&mut app.config_screen.search, &event, true, index.is_some()) {
        Press::Field => return,
        // A click into the unfocused list only focuses its row: its hidden highlight is no confirm.
        Press::Option if pane(app) == Pane::Groups => {
            app.config_screen.pane = Pane::Settings;
            app.config_screen.list.select(index.unwrap_or_default());
            return;
        }
        Press::Option | Press::Other => {}
    }
    if app.config_screen.list.confirmed(event).is_some() {
        edit_selected(app);
    }
}

/// A click on a sidebar group opens it, like Enter; an open editor closes on the release, so the pane changes once, unless its draft changed.
pub fn handle_group_mouse(app: &mut App, event: MouseEvent) {
    let opened = app.config_screen.group_list.selected();
    if let Some(index) = app.config_screen.group_list.mouse(event) {
        if !crate::config_edit::leave(app) {
            app.config_screen.group_list.select(opened);
            return;
        }
        open_group(app, index);
    }
}
