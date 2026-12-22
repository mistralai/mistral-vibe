//! Selectable region: resolve a screen drag into selectable cell spans and text.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;

use crate::app::App;
use crate::selection::flow::{resolve, Flow};
use crate::selection::fold::{self, Folds};
use crate::selection::table;
use crate::selection::RowChrome;

/// The scrolling document owned by a selectable region.
#[derive(Clone, Copy, Default, PartialEq, Eq)]
pub enum ScrollTarget {
    #[default]
    None,
    Transcript,
    Trust,
    /// A background task's output, which scrolls and grows under its selection.
    Output,
}

/// Stable identity for each concurrently painted selectable region.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RegionId {
    Main,
    Loading,
    Goal,
    BottomApp,
    RailWindow,
    CodePreview,
    /// The Sessions page preview's conversation, selected like the transcript.
    Preview,
    /// The Sessions page title and filters rows.
    SessionsTitle,
    /// The Sessions page preview's title, state and facts.
    PreviewHeader,
    /// The whole painted frame, for a press no other region claims (chrome, labels, buttons).
    Screen,
}

impl RegionId {
    pub const ALL: [RegionId; 10] = [
        RegionId::Main,
        RegionId::Loading,
        RegionId::Goal,
        RegionId::BottomApp,
        RegionId::RailWindow,
        RegionId::CodePreview,
        RegionId::Preview,
        RegionId::SessionsTitle,
        RegionId::PreviewHeader,
        RegionId::Screen,
    ];
}

/// The screen region a drag can select, published by whichever surface painted it.
#[derive(Clone, Copy, Default)]
pub struct Region {
    pub area: Rect,
    /// Screen y of document row zero, so a selection survives scrolling.
    pub top: i32,
    /// The region reserved its rightmost column for a scrollbar.
    pub scrollbar: bool,
    /// Most screens stop before the cell under the pointer; the transcript
    /// keeps it.
    pub end_exclusive: bool,
    /// The region can re-render its document off-screen, so a copy also reaches
    /// rows scrolled out of the viewport. Only the transcript can.
    pub document: bool,
    /// Which document edge-drags scroll, when they begin inside `scroll_area`.
    pub scroll_target: ScrollTarget,
    pub scroll_area: Rect,
    /// Text scrolls under the area: points count from `top`, so a selection follows the text.
    pub scroll_origin: bool,
}

impl Region {
    /// True when `at` is over selectable text (never the scrollbar gutter).
    pub fn contains(&self, at: (u16, u16)) -> bool {
        at.0 >= self.area.x
            && at.0 < self.area.right()
            && at.1 >= self.area.y
            && at.1 < self.area.bottom()
            && !(self.scrollbar
                && at.0 == self.area.right().saturating_sub(1)
                && (self.scroll_target != ScrollTarget::Trust
                    || (at.1 >= self.scroll_area.y && at.1 < self.scroll_area.bottom())))
    }

    /// Screen cell `at` in coordinates stable for the gesture's owner.
    pub fn point(&self, at: (u16, u16), scroll_target: ScrollTarget) -> (u16, i32) {
        let area = self.area;
        // Text past a scrolling area's edges is hidden, so a drag beyond them ends at the visible edge.
        let at = match self.scroll_origin && !area.is_empty() {
            true if at.1 < area.y => (area.x, area.y),
            true if at.1 >= area.bottom() => (area.right() - 1, area.bottom() - 1),
            _ => at,
        };
        (at.0, at.1 as i32 - self.origin(scroll_target))
    }

    /// The area without its scrollbar gutter, which is chrome.
    pub fn content(&self) -> Rect {
        Rect {
            width: self.area.width.saturating_sub(u16::from(self.scrollbar)),
            ..self.area
        }
    }

    pub fn scroll_target_at(&self, at: (u16, u16)) -> ScrollTarget {
        let area = self.scroll_area;
        if at.0 >= area.x && at.0 < area.right() && at.1 >= area.y && at.1 < area.bottom() {
            self.scroll_target
        } else {
            ScrollTarget::None
        }
    }

    pub(super) fn origin(&self, scroll_target: ScrollTarget) -> i32 {
        match scroll_target {
            ScrollTarget::None if self.scroll_origin => self.top,
            ScrollTarget::None => i32::from(self.area.y),
            ScrollTarget::Transcript | ScrollTarget::Trust | ScrollTarget::Output => self.top,
        }
    }
}

pub fn get(app: &App, id: RegionId) -> Region {
    match id {
        RegionId::Main => app.view.selection_region,
        RegionId::Loading => app.view.loading_selection_region,
        RegionId::Goal => app.view.goal_selection_region,
        RegionId::BottomApp => app.view.bottom_app_selection_region,
        RegionId::RailWindow => app.view.rail_window_selection_region,
        RegionId::CodePreview => app.code_preview.selection,
        RegionId::Preview => app.sessions_page.preview.view.selection,
        RegionId::SessionsTitle => app.sessions_page.title_selection,
        RegionId::PreviewHeader => app.sessions_page.header_selection,
        RegionId::Screen => super::screen::region(app),
    }
}

/// One selected row: inclusive screen columns `[x0, x1]` on screen row `y`.
pub type RowSpan = (u16, u16, u16);

/// Resolve the active selection against the painted frame.
pub fn spans(app: &App, buf: &Buffer, chat: Rect) -> Vec<RowSpan> {
    let Some(selection) = app.selection.region.as_ref() else {
        return Vec::new();
    };
    if let Some(table_cell) = &selection.table_cell {
        return table::screen_spans(app, table_cell, chat)
            .into_iter()
            .flat_map(|span| split(&app.view.selection_chrome, span))
            .collect();
    }
    let region = get(app, selection.owner);
    let (area, origin) = match selection.scroll_target {
        ScrollTarget::Trust | ScrollTarget::Output => (region.scroll_area, region.top),
        // The trust footer uses the full width, below the file-list scrollbar.
        ScrollTarget::None if region.scroll_target == ScrollTarget::Trust => {
            (region.area, region.origin(ScrollTarget::None))
        }
        target => (chat, region.origin(target)),
    };
    let area = match app.view.bottom_app_selection_halves {
        Some(halves) if selection.owner == RegionId::BottomApp => {
            half(halves, selection.anchor.0, area)
        }
        _ => area,
    };
    let (chrome, row_chrome, raw) = transcript_chrome(app, selection.owner);
    let spans = resolve(
        Flow {
            selection: (selection.anchor, selection.head),
            origin,
            end_exclusive: region.end_exclusive,
            chrome,
        },
        app.selection.granularity,
        buf,
        area,
        row_chrome,
        raw,
        false,
    );
    if selection.owner == RegionId::Preview {
        return super::preview::highlight(app, spans);
    }
    if selection.owner == RegionId::Loading && !app.code_preview.area.is_empty() {
        let popup = app.code_preview.area;
        return spans
            .into_iter()
            .filter(|&(y, x0, x1)| {
                !(popup.y..popup.bottom()).contains(&y) || x1 < popup.x || x0 >= popup.right()
            })
            .collect();
    }
    if !chrome {
        // A bottom-app box cuts its chrome cells (option prefixes, scrollbars) out of its row spans.
        let gaps = match selection.owner {
            RegionId::BottomApp => &app.view.bottom_app_selection_chrome,
            RegionId::CodePreview => &app.code_preview.gutters,
            RegionId::SessionsTitle => &app.sessions_page.title_chrome,
            RegionId::Screen => &app.view.screen_selection_chrome,
            _ => return spans,
        };
        return spans
            .into_iter()
            .flat_map(|span| split(gaps, span))
            .collect();
    }
    spans
        .into_iter()
        .flat_map(|span| split(&app.view.selection_chrome, span))
        .flat_map(|span| split(&app.view.selection_hangs, span))
        .collect()
}

/// Read the complete document selection, including rows outside the viewport.
pub fn extract_document(app: &App) -> Option<String> {
    let selection = app.selection.region.as_ref()?;
    if let Some(table_cell) = &selection.table_cell {
        return Some(table_cell.selected_text(&app.view.table_hitmap, app.selection.granularity));
    }
    let region = get(app, selection.owner);
    if selection.owner == RegionId::Main && app.trust.details.is_some() {
        let document = crate::ui::trust_folders_selection::selection_slice(app)?;
        let spans = resolve(
            Flow {
                selection: (selection.anchor, selection.head),
                origin: 0,
                end_exclusive: region.end_exclusive,
                chrome: false,
            },
            app.selection.granularity,
            &document.buffer,
            document.area,
            &[],
            &[],
            true,
        );
        return Some(document.extract(&spans));
    }
    if selection.scroll_target == ScrollTarget::Output {
        // Only the selected rows are painted, the first at y zero.
        let rows = [selection.anchor.1, selection.head.1].map(|row| row.max(0) as usize);
        let (first, last) = (rows[0].min(rows[1]), rows[0].max(rows[1]));
        let area = region.scroll_area;
        let (buffer, folds) = crate::ui::task_output::selection_document(app, area, first, last)?;
        let flow = Flow {
            selection: (selection.anchor, selection.head),
            origin: -i32::try_from(first).ok()?,
            end_exclusive: region.end_exclusive,
            chrome: false,
        };
        let granularity = app.selection.granularity;
        let spans = resolve(flow, granularity, &buffer, buffer.area, &[], &[], true);
        return Some(fold::extract(&buffer, &spans, &folds));
    }
    // A dialog paints everything it owns, so its copy comes from the frame.
    if !region.document {
        return None;
    }
    let document = crate::ui::transcript::selection_slice(app)?;
    let mut spans = resolve(
        Flow {
            selection: (selection.anchor, selection.head),
            origin: 0,
            end_exclusive: region.end_exclusive,
            chrome: true,
        },
        app.selection.granularity,
        &document.buffer,
        document.area,
        &document.chrome,
        &document.raw,
        true,
    );
    spans.retain(|(y, _, _)| document.margins.binary_search(y).is_err());
    Some(fold::extract(&document.buffer, &spans, &document.folds))
}

/// True when a press at `at` anchors a selection: inside the region and on a
/// cell some widget owns, since bare padding anchors nothing. The
/// chrome map belongs to its region: the transcript's padding and the
/// bottom-app box's prefixes and scrollbars.
pub fn selectable(app: &App, at: (u16, u16), owner: RegionId) -> bool {
    if !get(app, owner).contains(at) {
        return false;
    }
    let chrome = match owner {
        RegionId::Main => &app.view.selection_chrome,
        RegionId::BottomApp => &app.view.bottom_app_selection_chrome,
        RegionId::CodePreview => &app.code_preview.gutters,
        RegionId::Preview => &app.sessions_page.preview.view.gaps,
        RegionId::SessionsTitle => &app.sessions_page.title_chrome,
        _ => return true,
    };
    !chrome
        .iter()
        .any(|&(y, x0, x1)| y == at.1 && at.0 >= x0 && at.0 <= x1)
}

/// Whether a region with a chrome map covers `at` and marks it as chrome.
pub fn chrome_at(app: &App, at: (u16, u16)) -> bool {
    RegionId::ALL
        .into_iter()
        .filter(|&owner| owner != RegionId::Screen)
        .any(|owner| get(app, owner).contains(at) && !selectable(app, at, owner))
}

/// The columns of `area` a selection keeps to in a box split in `halves`: those of the half its anchor `column` is in.
fn half((left, right): (Rect, Rect), column: u16, area: Rect) -> Rect {
    let half = if column < left.right() { left } else { right };
    Rect {
        x: half.x,
        width: half.width,
        ..area
    }
}

/// Whether `owner` paints a transcript, with its row chrome and `/raw` rows.
fn transcript_chrome(app: &App, owner: RegionId) -> (bool, &[RowChrome], &[(u16, u16)]) {
    match owner {
        RegionId::Main => (true, &app.view.chrome_hitmap, &app.view.raw_hitmap),
        RegionId::Preview => {
            let view = &app.sessions_page.preview.view;
            (true, &view.row_chrome, &view.raws)
        }
        _ => (false, &[], &[]),
    }
}

/// Cut the cells a screen painted as chrome out of a row span.
pub(super) fn split(gaps: &[RowSpan], span: RowSpan) -> Vec<RowSpan> {
    let (y, x0, x1) = span;
    let mut spans = vec![span];
    for &(gap_y, gap_x0, gap_x1) in gaps {
        if gap_y != y || gap_x1 < x0 || gap_x0 > x1 {
            continue;
        }
        spans = spans
            .into_iter()
            .flat_map(|(y, x0, x1)| {
                if gap_x1 < x0 || gap_x0 > x1 {
                    return vec![(y, x0, x1)];
                }
                // A gap at column 0 leaves nothing on its left.
                let left = gap_x0.checked_sub(1).map(|hi| (y, x0, hi));
                left.into_iter()
                    .chain([(y, gap_x1 + 1, x1)])
                    .filter(|&(_, lo, hi)| lo <= hi && lo >= x0 && hi <= x1)
                    .collect::<Vec<_>>()
            })
            .collect();
    }
    spans
}

/// Read the selected text back from the rendered buffer, one line per row.
pub fn extract(buf: &Buffer, spans: &[RowSpan]) -> String {
    fold::extract(buf, spans, &Folds::default())
}

/// The soft-wrap folds of a region that copies from the painted frame.
pub fn folds(app: &App, id: RegionId) -> Folds {
    match id {
        RegionId::Loading => app.view.loading_selection_folds.clone(),
        RegionId::BottomApp => app.view.bottom_app_selection_folds.clone(),
        RegionId::Preview => app.sessions_page.preview.view.folds.clone(),
        RegionId::PreviewHeader => app.sessions_page.header_folds.clone(),
        RegionId::Main
        | RegionId::CodePreview
        | RegionId::Goal
        | RegionId::SessionsTitle
        | RegionId::RailWindow
        | RegionId::Screen => Folds::default(),
    }
}

#[cfg(test)]
mod tests;
