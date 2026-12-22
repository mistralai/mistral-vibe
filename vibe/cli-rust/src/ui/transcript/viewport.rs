//! Viewport-cull and paint transcript entries plus their hit maps.

use std::collections::HashSet;

use ratatui::layout::Rect;
use ratatui::text::Line;
use ratatui::widgets::{Paragraph, Wrap};
use ratatui::{buffer::Buffer, Frame};

use super::{entry, paint, search_highlight, table_cells, Outline};

mod hits;

use crate::selection::{RowChrome, TableCellHit};
use crate::transcript::Transcript;
use crate::ui::markdown;
use crate::utils::transcript_cache::{QueueSpacer, TranscriptLayout};
pub(super) use hits::push_chrome;

pub(super) fn document_height(
    banner: &[Line<'static>],
    layout: &TranscriptLayout,
    width: u16,
) -> u16 {
    let gap = u16::from(!layout.entries.is_empty());
    measure(banner, width)
        .saturating_add(gap)
        .saturating_add(layout.height)
}

pub(super) struct Hitmaps<'a> {
    pub entries: &'a mut Vec<(u16, u16, Option<u16>, String)>,
    pub links: &'a mut Vec<markdown::Link>,
    /// Border and edit-diff gutter columns of each painted entry's rows.
    pub chrome: &'a mut Vec<RowChrome>,
    /// Outline glyph cells of open groups, in screen rows and columns: a click there folds the group.
    pub outlines: &'a mut Vec<Outline>,
    /// `[top, bottom)` screen rows of `/raw` agent messages.
    pub raws: &'a mut Vec<(u16, u16)>,
    pub tables: &'a mut Vec<TableCellHit>,
    /// `(index, top, height)` of each painted entry, `top` relative to the viewport top.
    pub rows: &'a mut Vec<(usize, i32, u16)>,
    /// The banner cat's painted area, for its click-to-replay gesture.
    pub cat: &'a mut Option<Rect>,
    /// Hang indent cells cut out of the selection highlight, filled only while selecting.
    pub hangs: Option<&'a mut Vec<(u16, u16, u16)>>,
}

pub(super) struct Viewport<'a> {
    pub layout: &'a TranscriptLayout,
    pub area: Rect,
    pub width: u16,
    pub top: i32,
    /// The startup banner with the promo under it, and the promo's links.
    pub banner: &'a markdown::LinkedLines,
    pub spacer: QueueSpacer,
    pub pulse_frame: usize,
    pub selected: Option<&'a str>,
    pub selected_table: Option<&'a table_cells::SelectedCell>,
    pub paused: bool,
    pub queue_hints: &'a [crate::hints::Hint],
    /// The queue header's note on the slash command deferred while starting.
    pub queue_note: Option<&'a str>,
    /// `/raw`: agent messages show their Markdown source.
    pub raw: bool,
    pub rewind: Option<&'a str>,
    pub highlight: Option<&'a search_highlight::SearchHighlight>,
}

pub(super) fn render(
    expanded: &HashSet<String>,
    markdown_cache: &mut markdown::MarkdownCache,
    hitmaps: Hitmaps<'_>,
    mouse_position: Option<(u16, u16)>,
    transcript: &Transcript,
    frame: &mut Frame,
    viewport: Viewport<'_>,
) {
    let Hitmaps {
        entries: hitmap,
        links,
        chrome,
        outlines,
        raws,
        tables,
        rows,
        cat,
        mut hangs,
    } = hitmaps;
    let Viewport {
        layout,
        area,
        width,
        mut top,
        banner,
        spacer,
        pulse_frame,
        selected,
        selected_table,
        paused,
        queue_hints,
        queue_note,
        raw,
        rewind,
        highlight,
    } = viewport;
    let viewport_bottom = area.y as i32 + area.height as i32;
    let document_top = top;
    if let Some(hangs) = hangs.as_deref_mut() {
        super::document::hang_cells(hangs, area, top, (banner.lines(), banner.folds()), false);
    }
    top = place(
        frame,
        area,
        top,
        measure(banner.lines(), width),
        banner.lines(),
        false,
        |buffer, rect, offset| {
            *cat = crate::ui::banner::cat_click_area(rect, offset);
            let promo = markdown::screen_links(banner, false, rect, offset);
            hits::hover(buffer, &promo, mouse_position);
            links.extend(promo);
        },
    );
    if layout.entries.is_empty() {
        return;
    }
    top = place(frame, area, top, 1, &[Line::from("")], false, |_, _, _| {});
    let viewport_top = area.y as i32;
    let screen = [viewport_top, viewport_bottom];
    let cells_at = table_cells::Placement::new(area.x, document_top, screen, selected_table);
    let hidden_height = (viewport_top - top).max(0) as u16;
    let first = layout
        .entries
        .partition_point(|entry| entry.top.saturating_add(entry.height) <= hidden_height);
    let mut render_entry = |value: &crate::transcript::TranscriptEntry<'_>, expansion| {
        let queue = entry::QueueView {
            selected: selected == Some(value.id),
            paused,
            hints: queue_hints,
            note: queue_note,
        };
        let (rewind, cache) = (rewind == Some(value.id), Some(&mut *markdown_cache));
        entry::render(value, width, expansion, pulse_frame, queue, rewind, cache)
    };
    for positioned in layout.entries[first..]
        .iter()
        .filter(|entry| entry.height > 0)
    {
        let entry_y = top + i32::from(spacer.offset(positioned.top));
        if entry_y >= viewport_bottom {
            break;
        }
        let Some(value) = transcript.entry(positioned.index) else {
            continue;
        };
        let details = layout.details_of(positioned.index);
        let expansion = entry::ExpansionView::of(expanded, &value, details, raw);
        let content_visible = expansion.content_visible(&value);
        let rendered = render_entry(&value, expansion);
        if let Some(hangs) = hangs.as_deref_mut().filter(|_| content_visible) {
            let painted = (rendered.lines(), rendered.folds());
            super::document::hang_cells(hangs, area, entry_y, painted, positioned.prewrapped);
        }
        let bounds = viewport_top..viewport_bottom;
        let document_y = (entry_y - document_top) as u16;
        if content_visible {
            tables.extend(table_cells::collect(
                &value,
                rendered.table_cells(),
                document_y,
                cells_at,
            ));
        }
        let visible_top = entry_y.max(viewport_top);
        let visible_bottom = (entry_y + positioned.height as i32).min(viewport_bottom);
        if visible_bottom > visible_top {
            rows.push((positioned.index, entry_y - viewport_top, positioned.height));
            let details_header = details.filter(|group| group.first == positioned.index);
            let entry_y =
                hits::push_header(hitmap, entry_y, &bounds, details_header.map(|g| &g.key));
            let rail_top = entry_y.max(viewport_top);
            // A folded `Worked for` group paints none of its steps, tool group headers included.
            let shown = expansion.details.is_none_or(|step| step.expanded);
            let group_header = (value.group.as_ref()).filter(|group| group.first && shown);
            let content_top =
                hits::push_header(hitmap, entry_y, &bounds, group_header.map(|g| &g.key));
            let header = content_top + i32::from(rendered.header_offset(value.group.is_some()));
            let header = bounds.contains(&header).then_some(header as u16);
            let content_top = content_top.max(viewport_top);
            if content_visible && visible_bottom > content_top {
                hitmap.push((
                    content_top as u16,
                    visible_bottom as u16,
                    header,
                    value.id.to_owned(),
                ));
                if entry::is_raw(&value, raw) {
                    raws.push((content_top as u16, visible_bottom as u16));
                }
            }
            let rows = (rail_top, content_top, visible_bottom);
            hits::push_edges((chrome, outlines), rows, area.x, &expansion, &value);
        }
        paint::entry(
            frame,
            area,
            entry_y,
            positioned.height,
            rendered,
            positioned.prewrapped,
            |buffer, rect, offset, lines, folds, entry_links| {
                if !content_visible {
                    return;
                }
                if let Some(highlight) = highlight {
                    let skip = search_highlight::header_rows(&value, details, expansion.details);
                    search_highlight::paint_entry(
                        buffer,
                        rect,
                        (offset, skip, positioned.prewrapped),
                        (lines, folds),
                        value.id,
                        highlight,
                    );
                }
                hits::hover(buffer, &entry_links, mouse_position);
                links.extend(entry_links);
            },
        );
    }
    let document_y = |row| top + i32::from(spacer.offset(row)) - document_top;
    let entries = table_cells::Entries {
        transcript,
        layout,
        expanded,
        raw,
    };
    table_cells::collect_unwalked(tables, cells_at, entries, document_y, render_entry);
}

fn place(
    frame: &mut Frame,
    area: Rect,
    y: i32,
    height: u16,
    lines: &[Line<'static>],
    prewrapped: bool,
    decorate: impl FnOnce(&mut Buffer, Rect, u16),
) -> i32 {
    let bottom = y + height as i32;
    let viewport_top = area.y as i32;
    let viewport_bottom = viewport_top + area.height as i32;
    if bottom > viewport_top && y < viewport_bottom && height > 0 {
        let offset = (viewport_top - y).max(0) as u16;
        let screen_y = y.max(viewport_top);
        let height = (height - offset).min((viewport_bottom - screen_y) as u16);
        if height > 0 {
            let rect = Rect::new(area.x, screen_y as u16, area.width, height);
            paint::report_overflow(lines, area.width);
            if prewrapped {
                let buffer = frame.buffer_mut();
                for (row, line) in lines
                    .iter()
                    .skip(offset as usize)
                    .take(height as usize)
                    .enumerate()
                {
                    buffer.set_line(rect.x, rect.y + row as u16, line, area.width);
                }
            } else {
                let paragraph = Paragraph::new(lines.to_vec())
                    .wrap(Wrap { trim: false })
                    .scroll((offset, 0));
                frame.render_widget(paragraph, rect);
            }
            decorate(frame.buffer_mut(), rect, offset);
        }
    }
    bottom
}

fn fits(lines: &[Line<'static>], width: u16) -> bool {
    width > 0 && lines.iter().all(|line| line.width() <= width as usize)
}

pub(super) fn measure(lines: &[Line<'static>], width: u16) -> u16 {
    measure_known(lines, width, fits(lines, width))
}

pub(super) fn measure_known(lines: &[Line<'static>], width: u16, prewrapped: bool) -> u16 {
    if prewrapped {
        return lines.len() as u16;
    }
    Paragraph::new(lines.to_vec())
        .wrap(Wrap { trim: false })
        .line_count(width) as u16
}
