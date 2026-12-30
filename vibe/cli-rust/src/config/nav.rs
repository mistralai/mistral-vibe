//! `/config` pane moves: the group sidebar and the settings list.

use super::groups::{self, Pane};
use crate::app::App;

/// ↑↓/jk in the focused pane, wrapping; a new group starts at its first setting.
pub(super) fn step(app: &mut App, down: bool) {
    if groups::pane(app) == Pane::Groups {
        let count = app.config_screen.groups.len();
        let screen = &mut app.config_screen;
        let before = screen.group_list.selected();
        let moved = screen.group_list.step(down, count, true, |_| true);
        if moved && screen.group_list.selected() != before {
            screen.list.reset();
        }
        return;
    }
    let count = super::filtered(app).len();
    app.config_screen.list.step(down, count, true, |_| true);
}

/// PageUp/PageDown in the settings list, clamped.
pub(super) fn page(app: &mut App, down: bool) {
    if groups::pane(app) == Pane::Settings {
        let count = super::filtered(app).len();
        let page = app.config_screen.list_rows.clamp(1, 10);
        app.config_screen.list.page(down, count, page);
    }
}

/// Tab/←→ move between the panes; a search keeps the settings focused.
pub(super) fn focus(app: &mut App, pane: Option<Pane>) {
    if !app.config_screen.search.query.trim().is_empty() {
        return;
    }
    let screen = &mut app.config_screen;
    screen.pane = pane.unwrap_or(match screen.pane {
        Pane::Groups => Pane::Settings,
        Pane::Settings => Pane::Groups,
    });
}

/// Show group `index`'s settings and move into them, dropping any search.
pub fn open_group(app: &mut App, index: usize) {
    let screen = &mut app.config_screen;
    let searched = !screen.search.query.is_empty();
    if searched {
        crate::search_field::clear(&mut screen.search);
    }
    if searched || screen.group_list.selected() != index {
        screen.list.reset();
    }
    screen.group_list.select(index);
    screen.search.focused = false;
    screen.pane = Pane::Settings;
}

/// Esc past the search: a narrow screen's settings go back to its groups, else the page closes.
pub(super) fn back(app: &mut App) -> bool {
    if app.config_screen.single_pane && groups::pane(app) == Pane::Settings {
        app.config_screen.pane = Pane::Groups;
        return true;
    }
    false
}
