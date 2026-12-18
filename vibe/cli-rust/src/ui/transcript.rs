//! Transcript scrollback: renders flattened entries into wrapped lines, top-anchored until it overflows.

mod anchor;
mod banner;
pub(crate) mod diff;
mod difflib;
mod document;
mod entry;
mod layout;
mod outline;
mod paint;
mod preview;
mod search_highlight;
mod session_cursor;
pub mod sticky;
mod table_cells;
mod viewport;
mod waiting;

pub use diff::{gutter_width, language, occurrences, render_edit_diff, DiffOccurrence, DiffRow};
pub use difflib::{unified_diff, Hunk};

pub(crate) use document::selection_slice;
pub use outline::{fold_target_at, FoldTarget, Outline};
pub use preview::{draw_tail, Shown, Tail};

use ratatui::layout::Rect;
use ratatui::Frame;

use self::banner::banner;
use self::viewport::{document_height, measure, Hitmaps, Viewport};
use super::{markdown, scrollbar, theme};
use crate::app::{App, Surface};
use crate::selection::{RegionId, ScrollTarget};
use crate::utils::scroll::{absorb_growth, hold_top, scroll_view};
use crate::utils::transcript_cache::QueueSpacer;

/// Columns right of the content: a blank one, then the scrollbar's, so text never moves when it shows.
pub const GUTTER: u16 = 2;

/// Draw the transcript with `tail` blank rows after its document when they fit; return the screen row where they start.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect, tail: u16) -> Option<i32> {
    crate::mouse::register_region(app, area, crate::mouse::MouseTarget::Transcript);
    let queue_note = waiting::note(app);
    let paused = app.queue.header_shortcuts();
    let queue_hints = crate::ui::loading::queue_hints(app);
    let area = match &queue_note {
        // No queued prompt carries the header: the command waits under its own, at the bottom.
        Some(note) if !waiting::queues_prompts(app) => {
            waiting::draw_header(f, area, GUTTER, note, paused, &queue_hints)
        }
        _ => area,
    };
    let content_w = area.width.saturating_sub(GUTTER);
    let content_area = Rect {
        width: content_w,
        ..area
    };
    let selected = app.queue.selected.clone();
    let rewind = app.rewind.entry_id.clone();
    let raw = app.view.raw;
    let selected_table = app
        .selection
        .region
        .as_ref()
        .and_then(|selection| selection.table_cell.as_ref())
        .map(|selection| (selection.key.clone(), selection.head_offset()));
    let banner = banner(app, content_w, app.view.transcript.is_empty());
    let details = layout::DetailsContext::of(app);
    let cursor = session_cursor::Cursor::of(app);
    let search_highlight = search_highlight::SearchHighlight::of(app);
    let pending_search_scroll = app.transcript_search.pending_scroll.take();
    let selecting = app
        .selection
        .region
        .as_ref()
        .is_some_and(|region| region.owner == RegionId::Main);
    // A held drag keeps its rows under the pointer: streamed output must not scroll them away.
    let dragging = app.selection.drag == Some(Surface::Region(RegionId::Main))
        && app
            .selection
            .region
            .as_ref()
            .is_some_and(|selection| selection.scroll_target == ScrollTarget::Transcript);
    let older_pages = crate::older_history::pending(app);
    let view = &mut app.view;
    // The gutter, scrollbar included, is outside the selectable content.
    view.selection_region.area = content_area;
    view.selection_region.scrollbar = false;
    view.selection_region.scroll_target = ScrollTarget::Transcript;
    view.selection_region.scroll_area = area;
    // Only the transcript can re-render rows scrolled out of the viewport.
    view.selection_region.document = true;
    view.transcript_cache
        .ensure_context(content_w, theme::active_index(), paused, raw);
    view.transcript_cache
        .ensure_details(details.map(|context| context.running));
    view.selection_chrome.clear();
    view.selection_hangs.clear();
    view.entry_hitmap.clear();
    view.link_hitmap.clear();
    view.chrome_hitmap.clear();
    view.outline_hitmap.clear();
    view.raw_hitmap.clear();
    view.table_hitmap.clear();
    view.entry_rows.clear();
    view.banner_cat_area = None;
    let mouse_position = view.mouse_position;
    let pulse_frame = view.pulse_frame;
    // Rows the last frame's layout left out above: a new trim moves the rows the viewport shows.
    let last_trimmed = view.transcript_cache.trimmed();

    // Measuring stops once entries pass the rows under the banner.
    let banner_rows = measure(banner.lines(), content_w).saturating_add(1);
    let fitting = layout::build(
        &mut view.transcript_cache,
        &mut view.markdown_cache,
        &view.expanded,
        &view.transcript,
        (paused, raw, details),
        Some(area.height.saturating_sub(banner_rows)),
    )
    .map(|layout| document_height(banner.lines(), layout, content_w))
    .filter(|&document| document <= area.height)
    // The tail takes only rows the document leaves free, so it never scrolls the transcript.
    .map(
        |document| match document.saturating_add(tail) <= area.height {
            true => (document + tail, tail),
            false => (document, 0),
        },
    );
    if let Some((total, tail)) = fitting {
        // Short content flows from the top (banner top-left), no scrollbar; the queue stays at the bottom.
        view.scroll_to_entry = None;
        view.reveal_entry = None;
        view.sticky_prompt = None;
        view.sticky_steer = None;
        view.scroll_anchor = None;
        view.selection_scrollbar.clear();
        view.scroll = 0;
        view.scroll_target = 0;
        // A drag held as the content first overflows keeps the top rows it shows.
        view.last_total = area.height;
        view.at_top = true;
        // Fitting content's top is offset 0: Home keeps holding it until a page overflows it.
        view.top_pin = view.top_pin.and(older_pages.then_some(0));
        let top = area.y as i32;
        view.selection_region.top = top;
        let layout = view
            .transcript_cache
            .layout(view.transcript.revision())
            .expect("the fitting layout was cached");
        let spacer = layout.queue_spacer(area.height.saturating_sub(total));
        view.queue_spacer = spacer;
        viewport::render(
            &view.expanded,
            &mut view.markdown_cache,
            Hitmaps {
                entries: &mut view.entry_hitmap,
                links: &mut view.link_hitmap,
                chrome: &mut view.chrome_hitmap,
                outlines: &mut view.outline_hitmap,
                raws: &mut view.raw_hitmap,
                tables: &mut view.table_hitmap,
                rows: &mut view.entry_rows,
                cat: &mut view.banner_cat_area,
                hangs: selecting.then_some(&mut view.selection_hangs),
            },
            mouse_position,
            &view.transcript,
            f,
            Viewport {
                layout,
                area: content_area,
                width: content_w,
                top,
                banner: &banner,
                spacer,
                pulse_frame,
                selected: selected.as_deref(),
                selected_table: selected_table.as_ref(),
                paused,
                queue_hints: &queue_hints,
                queue_note: queue_note.as_deref(),
                raw,
                rewind: rewind.as_deref(),
                highlight: search_highlight.as_ref(),
            },
        );
        cursor.settle(
            view,
            &mut app.session_nav,
            f,
            (content_area, top + i32::from(banner_rows)),
        );
        return (tail > 0).then_some(top + i32::from(total - tail + spacer.height));
    }

    // Overflow: the scrollbar takes the gutter's last column.
    view.queue_spacer = QueueSpacer::default();
    let preparing = view.transcript_cache.preparing_history();
    let content_layout = layout::build(
        &mut view.transcript_cache,
        &mut view.markdown_cache,
        &view.expanded,
        &view.transcript,
        (paused, raw, details),
        None,
    )
    .expect("an unbounded layout is cached");
    let total = document_height(banner.lines(), content_layout, content_w);
    let document_top = measure(banner.lines(), content_w).saturating_add(1);
    let pin = sticky::Geometry {
        layout: content_layout,
        transcript: &view.transcript,
        top: document_top,
        height: area.height,
        width: content_w,
        max_scroll: total.saturating_sub(area.height),
        enabled: view.sticky_prompt_enabled,
    };
    let anchored = view.scroll_anchor.take().and_then(|scroll_anchor| {
        anchor::resolve(
            &scroll_anchor,
            &anchor::Document {
                layout: content_layout,
                transcript: &view.transcript,
                top: document_top,
                total,
                viewport: area.height,
                sticky: pin,
            },
        )
    });
    // Rows trimmed while history streams in are rows it just added above: the kept rows stay put.
    let newly_trimmed = match preparing {
        true => 0,
        false => i64::from(content_layout.trimmed) - i64::from(last_trimmed),
    };
    // Scrolled up: keep the viewport on the same lines as the document grows or trims its top.
    if !preparing && anchored.is_none() {
        let growth = i64::from(total) - i64::from(view.last_total) + newly_trimmed;
        let (scroll, target, pin) = (&mut view.scroll, &mut view.scroll_target, &mut view.top_pin);
        absorb_growth(scroll, target, pin, growth, dragging);
    }
    view.last_total = total;
    if let Some((scroll, target)) = anchored {
        view.scroll = scroll;
        view.scroll_target = target;
    }
    // Rewind selection asks for an entry to sit at the top of the viewport; the
    // layout that answers it only exists here.
    let landing = view.scroll_to_entry.take();
    if let Some(scroll) = landing.and_then(|index| sticky::scroll_to(&pin, index, total)) {
        view.scroll = scroll;
        view.scroll_target = scroll;
    }
    let entries = &content_layout.entries;
    let revealed = (view.reveal_entry.take()).and_then(|index| {
        entries
            .binary_search_by_key(&index, |entry| entry.index)
            .ok()
    });
    if let Some(entry) = revealed.map(|position| &entries[position]) {
        let first = document_top.saturating_add(entry.top);
        let rows = (first, first.saturating_add(entry.height.max(1)));
        let scroll = (&mut view.scroll, &mut view.scroll_target);
        session_cursor::show_rows(scroll, rows, (total, area.height, &pin));
    }
    if let Some(request) = pending_search_scroll.as_ref() {
        if let Some(scroll) = search_highlight::resolve_scroll(
            request,
            content_layout,
            &view.transcript,
            &view.expanded,
            &mut view.markdown_cache,
            &pin,
            (total, area.height, content_w, raw, pulse_frame),
        ) {
            view.scroll = scroll;
            view.scroll_target = scroll;
        }
    }
    let shown = (&view.transcript, &view.expanded);
    let scroll = (&mut view.scroll, &mut view.scroll_target);
    let items = cursor.reveal(
        shown,
        scroll,
        content_layout,
        (document_top, total, area.height, pin),
    );
    let paging = preparing || older_pages;
    let max_scroll = total.saturating_sub(area.height);
    hold_top(
        &mut view.top_pin,
        &mut view.scroll_target,
        max_scroll,
        paging,
    );
    let scroll = scroll_view(total, area.height, view.scroll);
    view.scroll = scroll.scroll;
    view.at_top = scroll.position == 0;
    view.scroll_target = view.scroll_target.min(max_scroll);
    let scrollbar_area = Rect {
        x: area.right().saturating_sub(1),
        width: 1,
        ..area
    };
    view.selection_scrollbar
        .update(scrollbar_area, total, area.height, scroll.position);
    let top = area.y as i32 - scroll.position as i32;
    view.selection_region.top = top;
    let pinned = sticky::measure(&pin, scroll.position);
    let covered = pinned.as_ref().map_or(0, |(_, _, shown)| *shown);
    // The pinned prompt owns the rows it covers, so a link under it never takes the hover.
    let hovered = mouse_position.filter(|&(_, y)| y >= area.y.saturating_add(covered));
    viewport::render(
        &view.expanded,
        &mut view.markdown_cache,
        Hitmaps {
            entries: &mut view.entry_hitmap,
            links: &mut view.link_hitmap,
            chrome: &mut view.chrome_hitmap,
            outlines: &mut view.outline_hitmap,
            raws: &mut view.raw_hitmap,
            tables: &mut view.table_hitmap,
            rows: &mut view.entry_rows,
            cat: &mut view.banner_cat_area,
            hangs: selecting.then_some(&mut view.selection_hangs),
        },
        hovered,
        &view.transcript,
        f,
        Viewport {
            layout: content_layout,
            area: content_area,
            width: content_w,
            top,
            banner: &banner,
            spacer: QueueSpacer::default(),
            pulse_frame,
            selected: selected.as_deref(),
            selected_table: selected_table.as_ref(),
            paused,
            queue_hints: &queue_hints,
            queue_note: queue_note.as_deref(),
            raw,
            rewind: rewind.as_deref(),
            highlight: search_highlight.as_ref(),
        },
    );
    cursor.paint(
        &mut app.session_nav,
        items,
        f,
        (content_area, top + i32::from(document_top), covered),
    );
    // Rows trimmed above moved the document up: keep a selection on its text.
    let moved = (-newly_trimmed).clamp(i32::MIN.into(), i32::MAX.into()) as i32;
    crate::selection::shift(app, RegionId::Main, moved);
    sticky::draw(app, f, content_area, pinned);
    scrollbar::draw(
        app,
        f,
        crate::mouse::MouseTarget::Transcript,
        scrollbar_area,
        total,
        area.height,
        scroll.position,
    );
    None
}
