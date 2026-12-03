//! The question tabs atop the question box, drawn with the browser tabs' spans
//! and wrapped between tabs over as many rows as they need.

use ratatui::layout::Rect;
use unicode_width::UnicodeWidthStr;

use super::browser_box::{tab_spans, TAB_GAP};
use super::question_layout::Row;
use super::theme;
use crate::app::App;
use crate::question_app::has_tabs;
use crate::utils::text::ellipsize;

/// The suffix of an answered question's tab.
const ANSWERED: &str = "✓";

/// A tab's `(question, column, width)` on its row.
type Cell = (usize, u16, u16);

/// One row of tabs: its runs and the cells of its tabs.
pub(super) type TabRow = (Row, Vec<Cell>);

/// The tabs wrapped between tabs to fit `width`, none without tabs.
pub(super) fn rows(app: &App, width: usize) -> Vec<TabRow> {
    if !has_tabs(app) {
        return Vec::new();
    }
    let gap = usize::from(TAB_GAP);
    let mut rows: Vec<TabRow> = Vec::new();
    let mut used = 0;
    for (index, name, check) in labels(app, width) {
        let open = index == app.question_app.current_question_idx;
        let spans = tab_spans(&name, check, open);
        let cells: usize = spans.iter().map(|(text, _)| text.width()).sum();
        match rows.last_mut() {
            Some((row, _)) if used + gap + cells <= width => {
                row.push((" ".repeat(gap), theme::on_bg::plain()));
                used += gap;
            }
            // The leading plain run keeps a row holding only the open tab from reading as a cursor bar.
            _ => {
                rows.push((vec![(String::new(), theme::on_bg::plain())], Vec::new()));
                used = 0;
            }
        }
        let Some((row, tabs)) = rows.last_mut() else {
            break;
        };
        row.extend(spans);
        tabs.push((index, used as u16, cells as u16));
        used += cells;
    }
    rows
}

/// The screen area of every tab visible in the box `content` scrolled by `scroll` rows.
pub(super) fn areas(tabs: &[TabRow], content: Rect, scroll: u16) -> Vec<(usize, Rect)> {
    let visible = scroll..scroll.saturating_add(content.height);
    let rows = tabs
        .iter()
        .enumerate()
        .map(|(offset, (_, cells))| (offset as u16, cells));
    rows.filter(|(offset, _)| visible.contains(offset))
        .flat_map(|(offset, cells)| {
            let y = content.y + offset - scroll;
            cells
                .iter()
                .map(move |&(question, x, width)| (question, Rect::new(content.x + x, y, width, 1)))
        })
        .collect()
}

/// Each question's index, header and `✓`, the header ellipsized so its padding and `✓` fit in `width`.
fn labels(
    app: &App,
    width: usize,
) -> impl Iterator<Item = (usize, String, Option<&'static str>)> + '_ {
    let state = &app.question_app;
    state
        .questions
        .iter()
        .enumerate()
        .map(move |(index, question)| {
            let header = match question.header.is_empty() {
                true => format!("Q{}", index + 1),
                false => question.header.clone(),
            };
            let check = state.answers.contains_key(&index).then_some(ANSWERED);
            let check_width = check.map_or(0, |check| check.width() + 1);
            let header = ellipsize(&header, width.saturating_sub(2 + check_width));
            (index, header, check)
        })
}
