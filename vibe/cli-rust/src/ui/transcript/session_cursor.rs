//! Navigation mode's cursor on the conversation: the items a frame lists, the scroll showing the cursor's, and its tinted block.

use std::collections::HashSet;

use ratatui::layout::Rect;
use ratatui::Frame;

use super::sticky;
use crate::app::{App, View};
use crate::session_nav::{self, items, Item, SessionNav};
use crate::transcript::Transcript;
use crate::utils::scroll::{offset_at, reveal};
use crate::utils::transcript_cache::TranscriptLayout;

/// Scroll document rows `[first, last)` into view: rows above land under the prompt pinned there, as a rewind landing does; rows below glide up just enough.
pub(super) fn show_rows(
    scroll: (&mut u16, &mut u16),
    (first, last): (u16, u16),
    (total, viewport, pin): (u16, u16, &sticky::Geometry<'_>),
) {
    let max_scroll = total.saturating_sub(viewport);
    let position = i32::from(max_scroll.saturating_sub(*scroll.0));
    let inset = sticky::inset(pin, position.max(0) as u16);
    let offset = match i32::from(first) < position + i32::from(inset) {
        true => sticky::scroll_to_row(pin, first, total),
        // The rows under the pinned prompt are no viewport: scrolling stops at the first row it leaves free.
        false => {
            let rows = viewport.saturating_sub(inset);
            let shown = reveal(position + i32::from(inset), rows, first, last);
            offset_at(total, viewport, shown - i32::from(inset))
        }
    };
    (*scroll.0, *scroll.1) = (offset, offset);
}

/// What the frame needs from navigation mode, read before the view is borrowed; `None` while the cursor is elsewhere.
pub(super) struct Cursor(Option<Moved>);

struct Moved {
    key: String,
    entering: Option<String>,
    reveal: bool,
}

impl Cursor {
    pub(super) fn of(app: &mut App) -> Self {
        let reveal = std::mem::take(&mut app.session_nav.reveal);
        let nav = &app.session_nav;
        // The child view is no navigation mode surface, and a picker or rewind over the mode owns the keys: neither lists items.
        let main = app.subagents.viewed_subagent_id.is_none()
            && app.rail.focused
            && app.focus() == crate::focus::Focus::Rail;
        let moved = nav.cursor.clone().filter(|_| main).map(|key| Moved {
            key,
            entering: nav.entering.clone(),
            reveal,
        });
        Self(moved)
    }

    /// The overflowing frame's items; scrolls the cursor's into view when a key moved it.
    pub(super) fn reveal(
        &self,
        (transcript, expanded): (&Transcript, &HashSet<String>),
        scroll: (&mut u16, &mut u16),
        layout: &TranscriptLayout,
        (top, total, viewport, pin): (u16, u16, u16, sticky::Geometry<'_>),
    ) -> Vec<Item> {
        let Some(moved) = &self.0 else {
            return Vec::new();
        };
        let items = items::list(transcript, layout, expanded);
        // Entering adds no scroll of its own: a glide jumps to where it was going, and the paint lands on what that frame shows.
        let entering = moved.key == session_nav::NEWEST;
        if entering {
            *scroll.0 = *scroll.1;
        }
        let at = session_nav::resolve(&items, &moved.key, moved.entering.as_deref());
        let Some(item) = at
            .map(|at| &items[at])
            .filter(|_| moved.reveal && !entering)
        else {
            return items;
        };
        let last = item.bottom.max(item.top.saturating_add(1));
        let rows = (top.saturating_add(item.top), top.saturating_add(last));
        show_rows(scroll, rows, (total, viewport, &pin));
        items
    }

    /// The short frame: no scroll, only the items and the band.
    pub(super) fn settle(
        &self,
        view: &View,
        nav: &mut SessionNav,
        f: &mut Frame,
        (area, first_entry): (Rect, i32),
    ) {
        let layout = (self.0.as_ref())
            .and_then(|_| view.transcript_cache.layout(view.transcript.revision()));
        let items = layout.map_or_else(Vec::new, |layout| {
            items::list(&view.transcript, layout, &view.expanded)
        });
        self.paint(nav, items, f, (area, first_entry, 0));
    }

    /// Hand the frame's items to navigation mode, then tint the cursor's item block; `covered` rows of `area` go under the pinned prompt.
    pub(super) fn paint(
        &self,
        nav: &mut SessionNav,
        items: Vec<Item>,
        f: &mut Frame,
        (area, first_entry, covered): (Rect, i32, u16),
    ) {
        let Some(moved) = &self.0 else {
            return;
        };
        session_nav::update(nav, items);
        if moved.key == session_nav::NEWEST {
            land(nav, f, (area, first_entry, covered));
        }
        let at = nav
            .cursor
            .as_deref()
            .and_then(|key| session_nav::resolve(&nav.items, key, None));
        let Some(item) = at.map(|at| &nav.items[at]) else {
            return;
        };
        if let Some(band) = band(&nav.items, item, f, (area, first_entry)) {
            crate::ui::list_hover::nav_cursor(f.buffer_mut(), band);
        }
    }
}

/// A cursor entering the conversation lands on the newest item painting on screen; with none, the nearest one scrolls in next frame.
fn land(nav: &mut SessionNav, f: &mut Frame, (area, first_entry, covered): (Rect, i32, u16)) {
    let items = &nav.items;
    // The pinned prompt paints over its rows after this: what they hold shows nothing.
    let covered = covered.min(area.height);
    let free = Rect::new(area.x, area.y + covered, area.width, area.height - covered);
    let painted =
        (items.iter().rev()).find(|item| band(items, item, f, (free, first_entry)).is_some());
    // An item whose blank or pinned-over rows alone show is the nearest one.
    let unpainted = (items.iter().rev()).find(|item| !rows(item, (area, first_entry)).is_empty());
    // The view above the oldest item's end, the banner filling it, comes down to it; below every item, a streaming answer or queued prompts filling it, it goes up to the newest.
    let above = (items.first())
        .is_some_and(|item| first_entry + i32::from(item.bottom) > i32::from(area.bottom()));
    let nearest = match above {
        true => items.first(),
        false => items.last(),
    };
    let Some(item) = painted.or(unpainted).or(nearest) else {
        return;
    };
    nav.reveal = painted.is_none();
    nav.owes_frame = nav.reveal;
    nav.cursor = Some(item.key.clone());
}

/// The screen rows of `item` inside `area`.
fn rows(item: &Item, (area, first_entry): (Rect, i32)) -> Vec<u16> {
    let visible = i32::from(area.y)..i32::from(area.bottom());
    let rows = first_entry + i32::from(item.top)..first_entry + i32::from(item.bottom);
    rows.filter(|y| visible.contains(y))
        .map(|y| y as u16)
        .collect()
}

/// The block `item` paints on screen, from its column to the right edge; `None` when none of its rows shows.
fn band(
    items: &[Item],
    item: &Item,
    f: &mut Frame,
    (area, first_entry): (Rect, i32),
) -> Option<Rect> {
    let rows = rows(item, (area, first_entry));
    // The left column, or inside an open group the column of the item's own chevron, past its groups' guides.
    let column = area.x + GUIDE * depth(items, item);
    // The band runs from the item's first painted row to its last: its gap rows, guides aside, stay unmarked.
    let painted: Vec<bool> = rows.iter().map(|&y| !blank(f, area, column, y)).collect();
    let first = painted.iter().position(|&p| p)?;
    let last = painted.iter().rposition(|&p| p)?;
    let (top, bottom) = (rows[first], rows[last]);
    Some(Rect::new(column, top, area.right() - column, bottom + 1 - top).intersection(area))
}

/// Columns each enclosing group's guide takes: `│ `.
const GUIDE: u16 = 2;

/// How many open groups enclose `item`.
fn depth(items: &[Item], item: &Item) -> u16 {
    let parent = |item: &Item| {
        let key = item.parent.as_deref()?;
        items.iter().find(|candidate| candidate.key == key)
    };
    std::iter::successors(parent(item), |item| parent(item)).count() as u16
}

/// Whether screen row `y` of `area` paints nothing from `column` on.
fn blank(f: &mut Frame, area: Rect, column: u16, y: u16) -> bool {
    let buffer = f.buffer_mut();
    (column..area.right()).all(|x| buffer[(x, y)].symbol().trim().is_empty())
}
