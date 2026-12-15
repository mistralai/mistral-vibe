//! Paint the region selection highlight and copy on a pending release.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;

use super::{notice, theme};
use crate::app::App;
use crate::selection::fold;
use crate::selection::region::{self, RegionId, RowSpan};

/// The non-scrolling region a surface that paints all its own text publishes
/// (the question box content, the loading row); its copy comes from the frame.
pub(crate) fn frame_region(area: Rect) -> crate::selection::Region {
    crate::selection::Region {
        area,
        top: i32::from(area.y),
        scrollbar: false,
        end_exclusive: false,
        document: false,
        ..crate::selection::Region::default()
    }
}

/// Register the loading row and the rail on it for mouse routing, and paint the selection overlay of the row and a working `tip` above it.
pub(crate) fn loading_region(app: &mut App, f: &mut Frame, area: Rect, tip: Rect) {
    crate::mouse::register_region(app, area, crate::mouse::MouseTarget::Loading);
    crate::mouse::register_region(app, app.rail.area, crate::mouse::MouseTarget::Rail);
    let selectable = match tip.is_empty() {
        true => area,
        false => area.union(tip),
    };
    if selectable != app.view.loading_selection_region.area {
        crate::selection::clear_region(app, RegionId::Loading);
    }
    app.view.loading_selection_region = frame_region(selectable);
    overlay_region(app, f, RegionId::Loading);
}

/// Register the goal row for mouse routing and paint its selection overlay.
pub(crate) fn goal_region(app: &mut App, f: &mut Frame, area: Rect) {
    crate::mouse::register_region(app, area, crate::mouse::MouseTarget::GoalRow);
    app.view.goal_selection_region = frame_region(area);
    overlay_region(app, f, RegionId::Goal);
}

/// Highlight the selection inside the main screen region.
pub fn overlay(app: &mut App, f: &mut Frame) {
    overlay_region(app, f, RegionId::Main);
}

/// Draw the transcript above a bottom app with its selection highlight and paint-time copy.
pub(crate) fn draw_transcript(app: &mut App, f: &mut Frame, area: Rect) {
    super::transcript::draw(app, f, area, 0);
    super::jump_to_bottom::draw(app, f, area);
    overlay(app, f);
}

/// Highlight the in-flight selection `owner` published, unless it is still a plain click.
pub fn overlay_region(app: &mut App, f: &mut Frame, owner: RegionId) {
    if app.selection.region.as_ref().is_none_or(|selection| {
        selection.owner != owner
            || crate::selection::is_collapsed(selection, app.selection.granularity)
    }) {
        return;
    }
    // The scrollbar gutter is chrome; selection stops one column short of it.
    let content_chat = region::get(app, owner).content();
    let spans = region::spans(app, f.buffer_mut(), content_chat);
    if !cache_and_copy(app, f, &spans) {
        return;
    }
    let spans = unhung(&spans, &region::folds(app, owner));
    let style = Style::default()
        .fg(theme::selection_fg())
        .bg(theme::selection_bg());
    let buf = f.buffer_mut();
    for &span in &spans {
        paint_row(buf, content_chat, style, span);
    }
    app.view.copy_light.paint(buf, &spans);
    app.view.selection_spans.extend(spans);
}

/// `spans` without the wrap indentation of folded rows, which the copy drops too.
fn unhung(spans: &[RowSpan], folds: &fold::Folds) -> Vec<RowSpan> {
    spans
        .iter()
        .filter_map(|&(y, x0, x1)| {
            let x0 = folds
                .at(y)
                .map_or(x0, |fold| x0.max(folds.x.saturating_add(fold.hang)));
            (x0 <= x1).then_some((y, x0, x1))
        })
        .collect()
}

/// On the finalized (pending) frame, extract the selected text once, cache it so
/// a copy key can read it with autocopy off, and copy it. Extraction re-renders
/// the transcript slice, so it must not run on every drag frame or spinner tick.
/// Returns false once a pending release turned out empty and cleared the selection.
fn cache_and_copy(app: &mut App, f: &mut Frame, spans: &[RowSpan]) -> bool {
    let Some((pending, owner)) = app
        .selection
        .region
        .as_ref()
        .map(|sel| (sel.pending_copy, sel.owner))
    else {
        return true;
    };
    // A frame-owned selection is cheap to read: cache it every paint for `honor_pending_copy`.
    if !pending && region::get(app, owner).document {
        return true;
    }
    let text = region::extract_document(app)
        .or_else(|| crate::selection::copy_preview(app, f.buffer_mut()))
        .unwrap_or_else(|| match owner {
            // Structure splits a screen row into several spans; they join on one line.
            RegionId::Screen => {
                fold::extract_joined(f.buffer_mut(), spans, &region::folds(app, owner))
            }
            _ => fold::extract(f.buffer_mut(), spans, &region::folds(app, owner)),
        });
    if !pending {
        if let Some(selection) = app.selection.region.as_mut() {
            selection.text = text;
        }
        return true;
    }
    if text.is_empty() {
        app.selection.region = None;
        return false;
    }
    if let Some(selection) = app.selection.region.as_mut() {
        selection.text = text.clone();
        selection.pending_copy = false;
    }
    autocopy(app, &text);
    true
}

/// Autocopy a transcript or bottom-bar selection and flash it; composer copies never flash, the user is editing there.
pub fn autocopy(app: &mut App, text: &str) {
    if notice::copy_if_autocopy(app, text) {
        flash(app);
    }
}

/// Flash a copied transcript or bottom-bar selection, unless its animation is off.
pub fn flash(app: &mut App) {
    if !app.session.startup_config.disable_selection_animation {
        app.view.copy_light.start();
    }
}

/// Highlight one row; a group header's label is dimmed, its marker keeps the raw selection style.
fn paint_row(buf: &mut Buffer, chat: Rect, style: Style, (y, x0, x1): RowSpan) {
    if is_group_header(buf, chat, y) {
        let label = group_label_style();
        for x in x0..=x1 {
            let Some(cell) = buf.cell_mut((x, y)) else {
                continue;
            };
            // The marker cell and its trailing pad sit before the label.
            let patch = if x < chat.x + 2 { style } else { label };
            cell.set_style(cell.style().remove_modifier(Modifier::all()).patch(patch));
        }
        return;
    }
    for x in x0..=x1 {
        if let Some(cell) = buf.cell_mut((x, y)) {
            cell.set_style(cell.style().patch(style));
        }
    }
}

/// A folded group header row: its status indicator glyph at the row's first cell.
fn is_group_header(buf: &Buffer, chat: Rect, y: u16) -> bool {
    buf.cell((chat.x, y))
        .is_some_and(|cell| matches!(cell.symbol(), "⏵" | "⏷" | "■" | "□"))
}

/// Selected group-header label: selection text at 55% opacity, or SGR dim on ANSI themes.
fn group_label_style() -> Style {
    /// The header's `text-opacity`.
    const TEXT_OPACITY: f32 = 0.55;

    let style = Style::default().bg(theme::selection_bg());
    if theme::is_ansi() {
        return style.fg(theme::selection_fg()).add_modifier(Modifier::DIM);
    }
    let fg = theme::blend(theme::selection_bg(), theme::selection_fg(), TEXT_OPACITY);
    style.fg(fg)
}
