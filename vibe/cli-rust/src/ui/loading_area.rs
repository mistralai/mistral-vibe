//! The loading area: narrator, spinner, rail, inline notice, and feedback bar.

use ratatui::layout::{Constraint, Layout, Rect};
use ratatui::Frame;

use super::{feedback_bar, loading, narrator, notice, rail};
use crate::app::App;

/// The loading-area row, mounted on every screen that keeps it: narrator,
/// spinner, rail, inline notice and feedback bar.
pub(crate) fn draw_loading_area(app: &mut App, f: &mut Frame, area: Rect) {
    // The top row stays blank to set the status off the transcript; a squeezed area drops it first.
    let pad = u16::from(area.height >= loading_height(app, area.width));
    let [_, area] = Layout::vertical([Constraint::Length(pad), Constraint::Fill(1)]).areas(area);
    // A squeezed area keeps the loading row: the block only gets the rows beyond it.
    let block = notice_block(app, area.width).min(area.height.saturating_sub(1));
    let [row_area, block_area] =
        Layout::vertical([Constraint::Fill(1), Constraint::Length(block)]).areas(area);
    // Beside a status rail, a one-row notice takes its own row above instead of squeezing it.
    let above_rail = block == 0 && notice_above_rail(app, area.width) && row_area.height > 1;
    let [above_area, content_area] = Layout::vertical([
        Constraint::Length(u16::from(above_rail)),
        Constraint::Fill(1),
    ])
    .areas(row_area);
    let notice_width = match block > 0 || above_rail {
        true => 0,
        false => notice::width(app),
    };
    let feedback_width = feedback_bar::width(app);
    let narrator_width = narrator::width(app);
    let others = narrator_width + notice_width + feedback_width + u16::from(feedback_width > 0);
    let rail_width = rail::width_beside(app, content_area.width, others);
    // The narrator row is laid out before the loading spinner; zero width
    // while idle keeps the split identical to before.
    let loading_chunks = Layout::horizontal([
        Constraint::Length(narrator_width),
        Constraint::Fill(1),
        Constraint::Length(rail_width),
        Constraint::Length(notice_width),
        Constraint::Length(u16::from(feedback_width > 0)),
        Constraint::Length(feedback_width),
    ])
    .split(content_area);

    narrator::draw(app, f, loading_chunks[0]);
    loading::draw(app, f, loading_chunks[1]);
    rail::draw_in(app, f, loading_chunks[2]);
    feedback_bar::draw(app, f, loading_chunks[5]);
    if block > 0 {
        notice::draw(app, f, block_area, true);
    } else if above_rail {
        let width = notice::width(app).min(above_area.width);
        let row = Rect {
            x: above_area.right() - width,
            width,
            ..above_area
        };
        notice::draw(app, f, row, false);
    } else {
        notice::draw(app, f, loading_chunks[3], false);
    }
}

/// Rows of the wrapped-failure block under the loading row: 0 when the notice fits beside the narrator and feedback.
fn notice_block(app: &App, width: u16) -> u16 {
    let feedback = feedback_bar::width(app);
    let others = narrator::width(app) + feedback + u16::from(feedback > 0);
    notice::block_rows(app, width.saturating_sub(others), width)
}

/// Whether a visible one-row notice takes its own row above the loading row instead of squeezing the rail.
fn notice_above_rail(app: &App, width: u16) -> bool {
    notice_block(app, width) == 0 && notice::width(app) > 0 && crate::rail::has_status_items(app)
}

/// Loading-area height: a blank row over one row by default, plus rows for wrapping, a notice above the rail, or a failure block.
pub(crate) fn loading_height(app: &App, width: u16) -> u16 {
    let line = loading_line_width(app, width);
    let rows = loading::failure::rows(app, width).max(loading::rows(app, line));
    let above = u16::from(notice_above_rail(app, width));
    rows.max(1)
        .saturating_add(1)
        .saturating_add(above)
        .saturating_add(notice_block(app, width))
}

/// The loading line's share of the row once the narrator, rail, notice and feedback take theirs.
fn loading_line_width(app: &App, width: u16) -> u16 {
    let above_rail = notice_above_rail(app, width);
    let notice = match notice_block(app, width) == 0 && !above_rail {
        true => notice::width(app),
        false => 0,
    };
    let feedback = feedback_bar::width(app);
    let others = narrator::width(app) + notice + feedback + u16::from(feedback > 0);
    width.saturating_sub(others + rail::width_beside(app, width, others))
}
