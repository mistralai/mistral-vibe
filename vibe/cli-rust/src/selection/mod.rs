//! Mouse text selection: click-chain granularity dispatched to one surface.

pub mod bottom_bar;
pub mod cells;
mod composer;
mod flow;
pub mod fold;
mod gesture;
mod paragraph;
mod preview;
pub mod region;
mod row_ranges;
pub mod screen;
mod snap;
pub mod structure;
mod table;
mod table_grid;

pub use bottom_bar::BottomBarSelection;
pub use composer::{blur_composer, in_input, offset_at};
pub use fold::{Fold, Folds};
pub use gesture::{chained, ClickChain, Granularity};
pub use paragraph::{line_through, Lines};
pub use preview::copy as copy_preview;
pub use region::{Region, RegionId, RowSpan, ScrollTarget};
pub use row_ranges::RowChrome;
pub use table::{
    TableCellHit, TableCellKey, TableCellSelection, TableCellSpan, TABLE_CELLS_COPY_SOURCE,
};

use crate::app::{App, Selection, Surface};

/// What a release resolved to, so the caller knows whether to run click actions.
pub enum Release {
    /// A selection was made; its copy is in flight and no click action runs.
    Selected,
    /// Press and release on the same region cell: a plain click.
    RegionClick,
    /// Nothing was selected and no surface claims the click.
    Nothing,
}

/// Start a gesture at `at`; the surface under the pointer owns it until release.
pub fn press(app: &mut App, at: (u16, u16)) {
    press_with_padding(app, at, RegionId::Main, false, true);
}

/// Start a region gesture even when `at` is on its bare centering padding.
pub fn press_including_padding(app: &mut App, at: (u16, u16)) {
    press_with_padding(app, at, RegionId::Main, true, true);
}

/// Start a gesture in a region that paints all its own text (the question box,
/// the loading row), so the copy comes from the painted frame.
pub fn press_owned(app: &mut App, at: (u16, u16), owner: RegionId) {
    press_with_padding(app, at, owner, false, false);
}

/// Like [`press_owned`], but allows starting a drag from bare padding / margin cells.
pub fn press_owned_including_padding(app: &mut App, at: (u16, u16), owner: RegionId) {
    press_with_padding(app, at, owner, true, false);
}

fn press_with_padding(
    app: &mut App,
    at: (u16, u16),
    owner: RegionId,
    include_padding: bool,
    include_composer: bool,
) {
    app.selection.bottom_bar = None;
    app.selection.press = Some(at);
    app.selection.press_owner = Some(owner);
    app.selection.dragged = false;
    app.selection.granularity = app.selection.chain.press(at, crate::clock::now());
    if include_composer {
        if let Some(offset) = offset_at(app, at) {
            app.selection.drag = Some(Surface::Composer);
            app.selection.region = None;
            composer::press(app, offset);
            return;
        }
    }
    let selectable = region::selectable(app, at, owner)
        || (include_padding && region::get(app, owner).contains(at));
    if selectable {
        app.chat_input.anchor = None;
        app.selection.drag = Some(Surface::Region(owner));
        let region = region::get(app, owner);
        let scroll_target = region.scroll_target_at(at);
        let point = region.point(at, scroll_target);
        let table_cell = (owner == RegionId::Main)
            .then(|| table::selection_at(app, at))
            .flatten();
        app.selection.region = Some(Selection {
            owner,
            anchor: point,
            head: point,
            pending_copy: false,
            edge_scroll: 0,
            scroll_target,
            table_cell,
            lines: None,
            text: String::new(),
        });
        paragraph::update(app);
        return;
    }
    app.selection.drag = None;
    app.selection.region = None;
}

/// Extend the in-flight selection to `at`; a gesture never changes owner.
pub fn drag(app: &mut App, at: (u16, u16)) {
    if app.selection.press.is_some_and(|press| press != at) {
        app.selection.dragged = true;
    }
    match app.selection.drag {
        Some(Surface::Composer) => {
            composer::drag(app, at);
            crate::completion_manager::refresh(app);
        }
        // The overlay clips a cross-boundary screen drag to the region's text.
        Some(Surface::Region(owner)) => {
            let (in_table, scroll_target) = app
                .selection
                .region
                .as_ref()
                .map(|selection| (selection.table_cell.is_some(), selection.scroll_target))
                .unwrap_or_default();
            let head = region::get(app, owner).point(at, scroll_target);
            let edge_row = if in_table {
                table::drag(app, at)
            } else {
                Some(i32::from(at.1))
            };
            let output = region::get(app, owner).scroll_area;
            let edge_scroll = match scroll_target {
                ScrollTarget::None => 0,
                // Past the output's top or bottom edge, it scrolls a row at a time.
                ScrollTarget::Output => match i32::from(at.1) {
                    row if row < i32::from(output.y) => -1,
                    row if row >= i32::from(output.bottom()) => 1,
                    _ => 0,
                },
                _ => edge_row.map_or(0, |row| {
                    app.view.selection_scrollbar.selection_edge_scroll(row)
                }),
            };
            if let Some(selection) = app.selection.region.as_mut() {
                selection.head = head;
                selection.edge_scroll = edge_scroll;
            }
            paragraph::update(app);
        }
        // The bottom bar routes its own drags through `bottom_bar::drag`.
        Some(Surface::BottomBar) | None => {}
    }
}

/// End the gesture and report what it resolved to.
pub fn release(app: &mut App) -> Release {
    stop_auto_scroll(app);
    let surface = app.selection.drag.take();
    let dragged = app.selection.dragged;
    app.selection.press = None;
    app.selection.dragged = false;
    // Only the word/paragraph expansion path counts as a drag, so a
    // plain char drag leaves the chain alive and the next press still chains.
    app.selection
        .chain
        .release(dragged && app.selection.granularity != Granularity::Char);
    match surface {
        Some(Surface::Composer) => {
            match composer::release(app) {
                // Without autocopy there is no copy and no notice.
                Some(text) if app.session.startup_config.autocopy_to_clipboard => {
                    crate::ui::notice::copied(app, &text);
                }
                _ => {}
            }
            Release::Selected
        }
        // The text is only known once the frame is painted, so the copy is
        // deferred to the overlay, which clears an empty selection itself.
        Some(Surface::Region(_)) => match app.selection.region.as_mut() {
            Some(selection) if !is_collapsed(selection, app.selection.granularity) => {
                selection.pending_copy = true;
                Release::Selected
            }
            _ => {
                app.selection.region = None;
                if dragged {
                    Release::Nothing
                } else {
                    Release::RegionClick
                }
            }
        },
        // The bottom bar owns a single-row column range, but rides the shared
        // click chain and release above so multi-click granularity carries over.
        Some(Surface::BottomBar) => bottom_bar::release(app),
        None => {
            app.selection.region = None;
            Release::Nothing
        }
    }
}

/// A char gesture whose head is still on its press cell selects nothing.
pub fn is_collapsed(selection: &Selection, granularity: Granularity) -> bool {
    selection.anchor == selection.head && granularity == Granularity::Char
}

/// A scroll drops the composer selection; a transcript one rides the document.
pub fn scrolled(app: &mut App) {
    blur_composer(app);
}

pub fn is_auto_scrolling(app: &App) -> bool {
    app.selection
        .region
        .as_ref()
        .is_some_and(|selection| selection.edge_scroll != 0)
}

pub fn auto_scroll(app: &mut App) -> bool {
    let Some((stored_edge_scroll, in_table, scroll_target)) =
        app.selection.region.as_ref().map(|selection| {
            (
                selection.edge_scroll,
                selection.table_cell.is_some(),
                selection.scroll_target,
            )
        })
    else {
        return false;
    };
    let edge_scroll = if in_table {
        table::head_screen_row(app).map_or(0, |row| {
            app.view.selection_scrollbar.selection_edge_scroll(row)
        })
    } else {
        stored_edge_scroll
    };
    if edge_scroll == 0 {
        stop_auto_scroll(app);
        return false;
    }
    let amount = u16::from(edge_scroll.unsigned_abs());
    let delta = match scroll_target {
        ScrollTarget::None => 0,
        ScrollTarget::Transcript => {
            let Some(max_scroll) = app.view.selection_scrollbar.max_scroll() else {
                stop_auto_scroll(app);
                return false;
            };
            let old_scroll = app.view.scroll;
            let scroll = if edge_scroll < 0 {
                old_scroll.saturating_add(amount).min(max_scroll)
            } else {
                old_scroll.saturating_sub(amount)
            };
            app.view.scroll = scroll;
            app.view.scroll_target = scroll;
            -(i32::from(scroll) - i32::from(old_scroll))
        }
        ScrollTarget::Trust => crate::trust_folders::scroll_by(app, i16::from(edge_scroll)),
        ScrollTarget::Output => crate::rail::scroll_by(app, i32::from(edge_scroll)),
    };
    if delta == 0 {
        stop_auto_scroll(app);
        return false;
    }
    if let Some(selection) = app.selection.region.as_mut() {
        selection.head.1 += delta;
    }
    paragraph::update(app);
    if in_table {
        table::follow_scroll(app);
    }
    true
}

pub fn stop_auto_scroll(app: &mut App) {
    if let Some(selection) = app.selection.region.as_mut() {
        selection.edge_scroll = 0;
    }
}

pub fn cancel_drag(app: &mut App) {
    app.selection.drag = None;
    app.selection.press = None;
    app.selection.dragged = false;
    app.selection.composer_anchor = None;
    app.selection.bottom_bar = None;
    stop_auto_scroll(app);
}

/// End a gesture whose release never arrived: keep and copy what it selected, run no click.
pub fn end_drag(app: &mut App) {
    if app.selection.drag.is_none() {
        return cancel_drag(app);
    }
    release(app);
}

/// Copy a selection whose copy is still armed before a new press replaces it, since its paint never comes.
pub fn honor_pending_copy(app: &mut App) {
    crate::ui::bottom_bar::honor_pending_copy(app);
    let Some(selection) = app.selection.region.as_ref().filter(|sel| sel.pending_copy) else {
        return;
    };
    let text = region::extract_document(app).unwrap_or_else(|| selection.text.clone());
    // Nothing read yet: leave the copy armed for the paint, which reads the frame.
    if text.is_empty() {
        return;
    }
    if let Some(selection) = app.selection.region.as_mut() {
        selection.text = text.clone();
        selection.pending_copy = false;
    }
    crate::ui::selection::autocopy(app, &text);
}

/// Move `owner`'s document selection by `rows`, when rows above it went away; one left with nothing selected clears.
pub fn shift(app: &mut App, owner: RegionId, rows: i32) {
    let left = region::get(app, owner).scroll_area.x;
    let Some(selection) = app.selection.region.as_mut() else {
        return;
    };
    if selection.owner != owner || selection.scroll_target == ScrollTarget::None || rows == 0 {
        return;
    }
    selection.anchor.1 += rows;
    selection.head.1 += rows;
    if let Some(lines) = selection.lines.as_mut() {
        lines.shift(rows);
    }
    let (start, end) = selection.endpoints();
    if start.1.max(end.1) < 0 {
        return clear_region(app, owner);
    }
    for point in [&mut selection.anchor, &mut selection.head] {
        if point.1 < 0 {
            *point = (left, 0);
        }
    }
}

/// Clear a selection when its rendered region disappears or changes content.
pub fn clear_region(app: &mut App, owner: RegionId) {
    if app
        .selection
        .region
        .as_ref()
        .is_some_and(|selection| selection.owner == owner)
    {
        app.selection.region = None;
    }
    if app.selection.drag == Some(Surface::Region(owner)) {
        cancel_drag(app);
    }
}
