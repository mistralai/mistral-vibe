//! Onboarding text-selection chrome detection and notice overlay.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::Frame;

use crate::app::App;
use crate::selection::cells::is_blank;
use crate::selection::region::RowSpan;
use crate::selection::RegionId;

/// Structural cells painted as chrome in onboarding: box borders, rules, bars, scrollbar eighths, and braille art.
pub(crate) fn is_structural_cell(symbol: &str) -> bool {
    let mut chars = symbol.chars();
    let Some(ch) = chars.next() else {
        return false;
    };
    if chars.next().is_some() {
        return false;
    }
    matches!(
        ch,
        '\u{2500}'..='\u{257F}'
            | '\u{2580}'..='\u{259F}'
            | '\u{2800}'..='\u{28FF}'
            | '\u{1FB82}'..='\u{1FB86}'
    )
}

/// Mark structural cells, explicit chrome, and adjacent padding as selection chrome gaps.
pub(super) fn collect_structural_chrome(
    buf: &Buffer,
    area: Rect,
    gaps: &mut Vec<RowSpan>,
    preview_box: Option<Rect>,
) {
    for y in area.y..area.bottom() {
        let mut is_chrome = vec![false; usize::from(area.width)];
        for (i, x) in (area.x..area.right()).enumerate() {
            let sym = buf.cell((x, y)).map_or("", |c| c.symbol());
            if is_structural_cell(sym) {
                is_chrome[i] = true;
            }
        }
        for &(gy, gx0, gx1) in gaps.iter() {
            if gy != y {
                continue;
            }
            for x in gx0.max(area.x)..=gx1.min(area.right().saturating_sub(1)) {
                is_chrome[usize::from(x - area.x)] = true;
            }
        }
        let has_text = (area.x..area.right()).enumerate().any(|(i, x)| {
            !is_chrome[i]
                && !buf
                    .cell((x, y))
                    .map_or("", |c| c.symbol())
                    .trim()
                    .is_empty()
        });
        gaps.retain(|&(gy, _, _)| gy != y);
        if !has_text {
            if area.width > 0 {
                gaps.push((y, area.x, area.right() - 1));
            }
            continue;
        }
        // Expand structural/explicit chrome into adjacent blanks while preserving preview code indentation.
        let structural = is_chrome.clone();
        for (i, &is_struct) in structural.iter().enumerate() {
            if !is_struct {
                continue;
            }
            let mut left = i;
            while left > 0 && !is_chrome[left - 1] && is_blank(buf, area.x + left as u16 - 1, y) {
                left -= 1;
                is_chrome[left] = true;
            }
            let limit = preview_indent_limit(buf, preview_box, area.x + i as u16, y)
                .map(|col| usize::from(col.saturating_sub(area.x)).min(is_chrome.len()))
                .unwrap_or(is_chrome.len());
            let mut right = i + 1;
            while right < limit && !is_chrome[right] && is_blank(buf, area.x + right as u16, y) {
                is_chrome[right] = true;
                right += 1;
            }
        }
        // Mark leading and trailing blank margins on text rows so drags highlight only text.
        for (i, chrome) in is_chrome.iter_mut().enumerate() {
            if is_blank(buf, area.x + i as u16, y) {
                *chrome = true;
            } else {
                break;
            }
        }
        for (i, chrome) in is_chrome.iter_mut().enumerate().rev() {
            if is_blank(buf, area.x + i as u16, y) {
                *chrome = true;
            } else {
                break;
            }
        }
        let mut run: Option<(u16, u16)> = None;
        for (i, &chrome) in is_chrome.iter().enumerate() {
            let x = area.x + i as u16;
            if chrome {
                run = Some(match run {
                    Some((start, _)) => (start, x),
                    None => (x, x),
                });
            } else if let Some((x0, x1)) = run.take() {
                gaps.push((y, x0, x1));
            }
        }
        if let Some((x0, x1)) = run {
            gaps.push((y, x0, x1));
        }
    }
}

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
    collect_structural_chrome(
        f.buffer_mut(),
        area,
        &mut app.view.bottom_app_selection_chrome,
        preview_box,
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
    let text = extract_onboarding(f.buffer_mut(), &spans, &folds);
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
}

/// Extract selected onboarding spans, joining multiple segments on the same row with spaces and rejoining folded wraps.
fn extract_onboarding(buf: &Buffer, spans: &[RowSpan], folds: &crate::selection::Folds) -> String {
    let mut text = String::new();
    let mut previous: Option<u16> = None;
    for &(y, x0, x1) in spans {
        let fold = folds.at(y);
        let x0 = fold.map_or(x0, |fold| x0.max(folds.x.saturating_add(fold.hang)));
        let row = crate::selection::fold::cells(buf, x0, x1, y);
        let row = row.trim_end();
        match (previous, fold) {
            (None, _) => {}
            (Some(above), _) if above == y => {
                if !row.is_empty() {
                    text.push_str("  ");
                }
            }
            (Some(above), Some(fold)) if !fold.breaks && above.checked_add(1) == Some(y) => {
                if !row.is_empty() {
                    text.extend(std::iter::repeat_n(' ', usize::from(fold.gap)));
                }
            }
            (Some(_), _) => text.push('\n'),
        }
        text.push_str(row);
        previous = Some(y);
    }
    text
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
