//! Scrollable rendering for pre-wrapped question-app rows.

use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::Frame;

use super::theme::{self, on_bg};
use super::{popup_box, runs, scrollbar};
use crate::app::App;
use crate::selection::{Fold, Folds};

pub(super) type Row = Vec<(String, Style)>;

/// The `(row, column, width)` chrome cells of every visible row (option prefixes,
/// scroll arrows), as selection-chrome gaps.
pub(super) fn chrome_gaps(
    chrome: &[(u16, u16, u16)],
    content: Rect,
    scroll: u16,
    visible: u16,
) -> Vec<crate::selection::RowSpan> {
    let mut gaps = Vec::new();
    for &(row, column, width) in chrome {
        if row < scroll || row >= scroll + visible {
            continue;
        }
        let x0 = content.x.saturating_add(column);
        let x1 = x0.saturating_add(width).saturating_sub(1);
        gaps.push((content.y + row - scroll, x0, x1));
    }
    gaps
}

/// The visible rows continuing a wrapped line, as selection folds.
pub(super) fn visible_folds(
    folds: &[(u16, u16)],
    content: Rect,
    scroll: u16,
    visible: u16,
) -> Folds {
    let rows = folds
        .iter()
        .filter(|(row, _)| *row >= scroll && *row < scroll + visible)
        .map(|&(row, gap)| {
            (
                content.y + row - scroll,
                Fold::hung(Some(gap), 0).unwrap_or_default(),
            )
        })
        .collect();
    Folds { x: content.x, rows }
}

pub(super) fn draw_box(
    app: &mut App,
    f: &mut Frame,
    area: Rect,
    rows: &[Row],
    scroll: u16,
    total: u16,
) {
    if area.height < 3 {
        return;
    }
    popup_box::frame(f, area, on_bg::border());
    let x = area.x + 2;
    let width = area.width.saturating_sub(4);
    let visible = area.height.saturating_sub(2);
    let shown = rows.iter().skip(scroll as usize).take(visible as usize);
    for (screen_row, row) in shown.enumerate() {
        let y = area.y + 1 + screen_row as u16;
        runs::draw_row(f, Rect::new(x, y, width, 1), row, theme::background());
    }
    let window = Rect::new(x, area.y + 1, width, visible);
    let target = crate::mouse::MouseTarget::Question;
    let (total, scroll) = (usize::from(total), usize::from(scroll));
    let x = area.right().saturating_sub(2);
    scrollbar::column(app, f, target, x, window, total, scroll);
}
