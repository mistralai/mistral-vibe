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
    let [pad_area, area] =
        Layout::vertical([Constraint::Length(pad), Constraint::Fill(1)]).areas(area);
    // A squeezed area keeps the loading row: the block only gets the rows beyond it.
    let block = notice_block(app, area.width).min(area.height.saturating_sub(1));
    let [content_area, block_area] =
        Layout::vertical([Constraint::Fill(1), Constraint::Length(block)]).areas(area);
    // A one-row notice takes the blank row above the status row; only a squeezed area lets it share the status row.
    let on_pad = pad > 0 && block == 0 && notice::width(app) > 0;
    let notice_width = match block > 0 || on_pad {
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
    } else if on_pad {
        notice::draw(app, f, pad_area, false);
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

/// Loading-area height: a blank row over one row by default, plus rows for wrapping or a failure block.
pub(crate) fn loading_height(app: &App, width: u16) -> u16 {
    let line = loading_line_width(app, width);
    let rows = loading::failure::rows(app, width).max(loading::rows(app, line));
    rows.max(1)
        .saturating_add(1)
        .saturating_add(notice_block(app, width))
}

/// The loading line's share of the row once the narrator, rail and feedback take theirs.
fn loading_line_width(app: &App, width: u16) -> u16 {
    let feedback = feedback_bar::width(app);
    let others = narrator::width(app) + feedback + u16::from(feedback > 0);
    width.saturating_sub(others + rail::width_beside(app, width, others))
}
