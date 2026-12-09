//! The loading area: narrator, spinner, rail, inline notice, feedback bar, and optional completion tip.

use ratatui::layout::{Constraint, Layout, Rect};
use ratatui::Frame;

use super::{feedback_bar, loading, narrator, notice, rail, user_hint};
use crate::app::App;
use crate::user_hints::Kind;

/// The loading-area row, mounted on every screen that keeps it: narrator,
/// spinner, rail, inline notice, feedback bar, and optional completion tip.
pub(crate) fn draw_loading_area(app: &mut App, f: &mut Frame, area: Rect, screen_height: u16) {
    let tip_w = tip_width(app, area.width);
    let tip = user_hint::line(app, Kind::Completion, tip_w, screen_height);
    // A squeezed area keeps the loading row: the block only gets the rows beyond it.
    let block = notice_block(app, area.width).min(area.height.saturating_sub(2));
    let [row_area, block_area] =
        Layout::vertical([Constraint::Fill(1), Constraint::Length(block)]).areas(area);
    // Beside a status rail or tip, a one-row notice sits on the row above it instead of squeezing it.
    let above_rail =
        block == 0 && row_area.height > 1 && (crate::rail::has_status_items(app) || tip.is_some());
    let notice_width = match block > 0 || above_rail {
        true => 0,
        false => notice::width(app),
    };
    let feedback_width = feedback_bar::width(app);
    let narrator_width = narrator::width(app);
    let others = narrator_width + notice_width + feedback_width + u16::from(feedback_width > 0);
    let rail_width = rail::width_beside(app, row_area.width, others);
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
    .split(row_area);

    narrator::draw(app, f, loading_chunks[0]);
    loading::draw(app, f, loading_chunks[1]);
    rail::draw_in(app, f, loading_chunks[2]);
    feedback_bar::draw(app, f, loading_chunks[5]);
    if block > 0 {
        notice::draw(app, f, block_area, true);
    } else if above_rail {
        let width = notice::width(app).min(row_area.width);
        let row = Rect {
            x: row_area.right() - width,
            y: row_area.bottom() - 2,
            width,
            height: 1,
        };
        notice::draw(app, f, row, false);
    } else {
        notice::draw(app, f, loading_chunks[3], false);
    }
    if let Some(tip) = tip.filter(|_| row_area.height > 1) {
        let row = Rect {
            y: row_area.bottom() - 1,
            height: 1,
            width: tip_w.min(row_area.width),
            ..row_area
        };
        user_hint::draw(app, f, row, tip);
    }
}

/// Columns a completion tip gets on the loading row: all of them, less the rail and a gap beside it.
fn tip_width(app: &App, width: u16) -> u16 {
    match rail::width_beside(app, width, 0) {
        0 => width,
        rail => width.saturating_sub(rail + 1),
    }
}

/// Rows of the wrapped-failure block under the loading row: 0 when the notice fits beside the narrator and feedback.
fn notice_block(app: &App, width: u16) -> u16 {
    let feedback = feedback_bar::width(app);
    let others = narrator::width(app) + feedback + u16::from(feedback > 0);
    notice::block_rows(app, width.saturating_sub(others), width)
}

/// Loading-area height: a completion tip takes the loading row.
pub(crate) fn loading_height(app: &App, width: u16, screen_height: u16) -> u16 {
    let base = if app.view.transcript.is_empty() { 3 } else { 2 };
    let line = loading_line_width(app, width);
    let rows = loading::failure::rows(app, width).max(loading::rows(app, line));
    let tip_rows = user_hint::rows(app, Kind::Completion, tip_width(app, width), screen_height);
    base.max(rows.max(tip_rows).saturating_add(1)) + notice_block(app, width)
}

/// The loading line's share of the row once the narrator, rail, notice and feedback take theirs.
fn loading_line_width(app: &App, width: u16) -> u16 {
    let above_rail = crate::rail::has_status_items(app);
    let notice = match notice_block(app, width) == 0 && !above_rail {
        true => notice::width(app),
        false => 0,
    };
    let feedback = feedback_bar::width(app);
    let others = narrator::width(app) + notice + feedback + u16::from(feedback > 0);
    width.saturating_sub(others + rail::width_beside(app, width, others))
}
