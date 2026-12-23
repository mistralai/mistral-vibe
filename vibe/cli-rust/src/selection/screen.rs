//! Screen selection: text no surface selects (chrome, labels, buttons) is selected from the painted frame.

use ratatui::layout::Rect;

use crate::app::{App, Selection, Surface};
use crate::mouse::MouseTarget;
use crate::selection::{region, Region, RegionId, ScrollTarget};

/// Start a selection over the painted frame at `at`, bounded to `pane`, the target under the press and its area.
pub fn press(app: &mut App, at: (u16, u16), pane: Option<(MouseTarget, Rect)>) {
    // A surface that tried to select already advanced the click chain for this press.
    if app.selection.press != Some(at) {
        app.selection.press = Some(at);
        app.selection.dragged = false;
        app.selection.granularity = app.selection.chain.press(at, crate::clock::now());
    }
    app.view.screen_selection_pane = pane;
    app.selection.bottom_bar = None;
    app.selection.drag = Some(Surface::Region(RegionId::Screen));
    app.selection.region = Some(Selection {
        owner: RegionId::Screen,
        anchor: (0, 0),
        head: (0, 0),
        pending_copy: false,
        edge_scroll: 0,
        scroll_target: ScrollTarget::None,
        table_cell: None,
        lines: None,
        text: String::new(),
    });
    let point = region::get(app, RegionId::Screen).point(at, ScrollTarget::None);
    if let Some(selection) = app.selection.region.as_mut() {
        selection.anchor = point;
        selection.head = point;
    }
    super::paragraph::update(app);
}

/// Whether a press at `at` can start a screen selection: on the frame, off its structure.
pub fn selectable(app: &App, at: (u16, u16)) -> bool {
    app.view.screen_selection_region.contains(at)
        && !app
            .view
            .screen_selection_chrome
            .iter()
            .any(|&(y, x0, x1)| y == at.1 && at.0 >= x0 && at.0 <= x1)
}

/// The region a screen selection resolves in: its pane, scrolled with the pane's text, or the whole frame.
pub fn region(app: &App) -> Region {
    let owned = app
        .selection
        .region
        .as_ref()
        .is_some_and(|selection| selection.owner == RegionId::Screen);
    // It stops before the cell under the pointer, so a drag to the next cell selects one character.
    let Some((target, area)) = app.view.screen_selection_pane.filter(|_| owned) else {
        return Region {
            end_exclusive: true,
            ..app.view.screen_selection_region
        };
    };
    Region {
        top: i32::from(area.y) - scroll(app, target, area) as i32,
        scroll_origin: true,
        end_exclusive: true,
        ..crate::ui::selection::frame_region(area)
    }
}

/// Rows the scrolling body painted under `area` has scrolled; zero for any other area.
fn scroll(app: &App, target: MouseTarget, area: Rect) -> usize {
    match target {
        MouseTarget::ReleaseNotes => {
            let notes = &app.release_notes;
            match area == notes.search.area || area == notes.link_area {
                true => 0,
                false => notes.scroll,
            }
        }
        MouseTarget::Config if area != app.config_screen.search.area => {
            app.config_screen.list.scroll()
        }
        MouseTarget::ConfigDetails => app.config_screen.details.scroll,
        MouseTarget::ConfigEditor => {
            let Some(edit) = app.config_screen.edit.as_ref() else {
                return 0;
            };
            // A choice list scrolls its highlight; a locked value box scrolls its text.
            match edit.field.writable && !crate::config_edit::choices(&edit.field).is_empty() {
                true => edit.list.scroll(),
                false => edit.scroll,
            }
        }
        _ => 0,
    }
}

/// Drop a screen selection whose pane was not painted this frame where it was (closed, resized, moved), since its cells no longer hold its text.
pub fn keep_pane(app: &mut App) {
    let Some((target, area)) = app.view.screen_selection_pane else {
        return;
    };
    if crate::mouse::registered(app, target, area) {
        return;
    }
    app.view.screen_selection_pane = None;
    // A drag cut short ends without a click on the target under it.
    if dragging(app) {
        crate::mouse::release_clicks_nothing(app);
    }
    crate::selection::clear_region(app, RegionId::Screen);
}

/// Drop a screen selection over the details pane whose shown item changed under it.
pub fn clear_details_pane(app: &mut App) {
    let Some((target, _)) = app.view.screen_selection_pane else {
        return;
    };
    if target != MouseTarget::ConfigDetails {
        return;
    }
    app.view.screen_selection_pane = None;
    if dragging(app) {
        crate::mouse::release_clicks_nothing(app);
    }
    crate::selection::clear_region(app, RegionId::Screen);
}

/// Whether the gesture in flight selects from the painted frame.
pub fn dragging(app: &App) -> bool {
    app.selection.drag == Some(Surface::Region(RegionId::Screen))
}

/// Drop a screen selection that turned out to be a click, keeping the press for the target's click.
pub fn drop_click(app: &mut App) {
    app.selection.drag = None;
    app.selection.region = None;
}
