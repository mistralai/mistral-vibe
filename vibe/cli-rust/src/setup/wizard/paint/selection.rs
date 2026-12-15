//! Onboarding text-selection chrome detection and notice overlay.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::Frame;

use crate::app::App;
use crate::selection::cells::is_blank;
use crate::selection::RegionId;

/// Inside the theme preview pane, stop border-padding expansion before content/code indentation.
fn preview_indent_limit(
    buf: &Buffer,
    preview_box: Option<Rect>,
    border_x: u16,
    y: u16,
) -> Option<u16> {
    let pane = preview_box?;
    if border_x != pane.x || y <= pane.y || y + 1 >= pane.bottom() {
        return None;
    }
    let content_x = pane.x.saturating_add(4);
    let fence_pad = match crate::ui::theme::md_widget_fence_bg() {
        Some(bg) if buf.cell((content_x, y)).is_some_and(|c| c.bg == bg) => 2,
        _ => 0,
    };
    Some(content_x.saturating_add(fence_pad))
}

/// Publish the onboarding selectable region, exclude structural chrome, paint the selection overlay, and draw any copy notice.
pub(super) fn finish(app: &mut App, f: &mut Frame, area: Rect, preview_box: Option<Rect>) {
    app.view.bottom_app_selection_region = crate::ui::selection::frame_region(area);
    app.view.bottom_app_selection_halves = None;
    for track in crate::mouse::scrollbar_tracks(app, area) {
        let cells = (track.y..track.bottom()).map(|y| (y, track.x, track.right() - 1));
        app.view.bottom_app_selection_chrome.extend(cells);
    }
    let buf: &Buffer = f.buffer_mut();
    crate::selection::structure::collect_chrome(
        buf,
        area,
        &mut app.view.bottom_app_selection_chrome,
        |border_x, y| preview_indent_limit(buf, preview_box, border_x, y),
    );
    app.view
        .bottom_app_selection_folds
        .rows
        .sort_by_key(|(y, _)| *y);
    overlay_onboarding(app, f);
    draw_notice(app, f, area);
}

/// Highlight and copy the onboarding selection, filtering any blank-only remainder spans.
fn overlay_onboarding(app: &mut App, f: &mut Frame) {
    if app.selection.region.as_ref().is_none_or(|selection| {
        selection.owner != RegionId::BottomApp
            || crate::selection::is_collapsed(selection, app.selection.granularity)
    }) {
        return;
    }
    let content = crate::selection::region::get(app, RegionId::BottomApp).content();
    let mut spans = crate::selection::region::spans(app, f.buffer_mut(), content);
    spans.retain(|&(y, x0, x1)| (x0..=x1).any(|x| !is_blank(f.buffer_mut(), x, y)));
    let pending = app
        .selection
        .region
        .as_ref()
        .is_some_and(|sel| sel.pending_copy);
    let folds = crate::selection::region::folds(app, RegionId::BottomApp);
    let text = crate::selection::fold::extract_joined(f.buffer_mut(), &spans, &folds);
    if !pending {
        if let Some(selection) = app.selection.region.as_mut() {
            selection.text = text;
        }
    } else if text.is_empty() {
        app.selection.region = None;
        return;
    } else {
        if let Some(selection) = app.selection.region.as_mut() {
            selection.text = text.clone();
            selection.pending_copy = false;
        }
        crate::ui::selection::autocopy(app, &text);
    }
    let style = ratatui::style::Style::default()
        .fg(crate::ui::theme::selection_fg())
        .bg(crate::ui::theme::selection_bg());
    let buf = f.buffer_mut();
    for &(y, x0, x1) in &spans {
        for x in x0..=x1 {
            if let Some(cell) = buf.cell_mut((x, y)) {
                cell.set_style(cell.style().patch(style));
            }
        }
    }
    app.view.copy_light.paint(buf, &spans);
    app.view.selection_spans.extend(spans);
}

/// Paint the clipboard copy notice on the last row of the onboarding screen.
fn draw_notice(app: &mut App, f: &mut Frame, area: Rect) {
    if area.height == 0 || area.width < 3 {
        return;
    }
    let row = Rect::new(
        area.x + 1,
        area.bottom() - 1,
        area.width.saturating_sub(2),
        1,
    );
    crate::ui::notice::draw(app, f, row, false);
}
