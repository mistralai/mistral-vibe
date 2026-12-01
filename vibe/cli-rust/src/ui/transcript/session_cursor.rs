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
        let at = session_nav::resolve(&items, &moved.key, moved.entering.as_deref());
        let Some(item) = at.map(|at| &items[at]).filter(|_| moved.reveal) else {
            return items;
        };
        let max_scroll = total.saturating_sub(viewport);
        let position = i32::from(max_scroll.saturating_sub(*scroll.0));
        let last = item.bottom.max(item.top.saturating_add(1));
        let (first, last) = (top.saturating_add(item.top), top.saturating_add(last));
        // Above the viewport, the item lands under whatever prompt pins at its row, as a rewind landing does.
        let above =
            i32::from(first) < position + i32::from(sticky::inset(&pin, position.max(0) as u16));
        let offset = match above {
            true => sticky::scroll_to_row(&pin, first, total),
            // The rows under the pinned prompt are no viewport: scrolling stops at the first row it leaves free.
            false => {
                let inset = sticky::inset(&pin, position.max(0) as u16);
                let rows = viewport.saturating_sub(inset);
                let shown = reveal(position + i32::from(inset), rows, first, last);
                offset_at(total, viewport, shown - i32::from(inset))
            }
        };
        (*scroll.0, *scroll.1) = (offset, offset);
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
        let layout = (self.0.as_ref()).and_then(|_| {
            view.transcript_cache
                .layout(view.transcript.revision(), area.width)
        });
        let items = layout.map_or_else(Vec::new, |layout| {
            items::list(&view.transcript, layout, &view.expanded)
        });
        self.paint(nav, items, f, (area, first_entry));
    }

    /// Hand the frame's items to navigation mode, then tint the cursor's item block.
    pub(super) fn paint(
        &self,
        nav: &mut SessionNav,
        items: Vec<Item>,
        f: &mut Frame,
        (area, first_entry): (Rect, i32),
    ) {
        if self.0.is_none() {
            return;
        }
        session_nav::update(nav, items);
        let at = nav
            .cursor
            .as_deref()
            .and_then(|key| session_nav::resolve(&nav.items, key, None));
        let Some(item) = at.map(|at| &nav.items[at]) else {
            return;
        };
        let visible = i32::from(area.y)..i32::from(area.bottom());
        let rows = first_entry + i32::from(item.top)..first_entry + i32::from(item.bottom);
        let rows: Vec<u16> = rows
            .filter(|y| visible.contains(y))
            .map(|y| y as u16)
            .collect();
        // The left column, or inside an open group the column of the item's own chevron, past its groups' guides.
        let column = area.x + GUIDE * depth(&nav.items, item);
        // The band runs from the item's first painted row to its last: its gap rows, guides aside, stay unmarked.
        let painted: Vec<bool> = rows.iter().map(|&y| !blank(f, area, column, y)).collect();
        let first = painted.iter().position(|&p| p).unwrap_or(rows.len());
        let last = painted.iter().rposition(|&p| p).map_or(0, |at| at + 1);
        let (Some(&top), Some(&bottom)) = (rows.get(first), rows.get(last.saturating_sub(1)))
        else {
            return;
        };
        // The whole block the item paints, from its column to the right edge, tinted under its text.
        let band =
            Rect::new(column, top, area.right() - column, bottom + 1 - top).intersection(area);
        crate::ui::list_hover::tint(f.buffer_mut(), band);
    }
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
