//! The loading area: narrator, spinner, rail, inline notice, feedback bar, and optional user tip.

use ratatui::layout::{Constraint, Layout, Rect};
use ratatui::Frame;

use super::{feedback_bar, loading, narrator, notice, rail, user_hint};
use crate::app::{App, Status};

/// The loading-area row, mounted on every screen that keeps it: narrator,
/// spinner, rail, inline notice, feedback bar, and optional user tip.
pub(crate) fn draw_loading_area(app: &mut App, f: &mut Frame, area: Rect, screen_height: u16) {
    let tip_w = tip_width(app, area.width);
    let tip_lines = user_hint::lines(app, tip_w, screen_height);
    let tip_rows = tip_lines.len() as u16;
    let tip_above = tip_rows > 0 && row1_occupied(app);
    // Reuse the reserved top row above the loader; only a 2-row wrapped tip adds 1 row above.
    let extra_top = if tip_above {
        tip_rows
            .saturating_sub(1)
            .min(area.height.saturating_sub(2))
    } else {
        0
    };
    let [_, main_area] =
        Layout::vertical([Constraint::Length(extra_top), Constraint::Fill(1)]).areas(area);
    let tip_top_y = area.y;
    // A squeezed area keeps the loading row: the block only gets the rows beyond it.
    let block = notice_block(app, main_area.width).min(main_area.height.saturating_sub(2));
    let [row_area, block_area] =
        Layout::vertical([Constraint::Fill(1), Constraint::Length(block)]).areas(main_area);
    let inline_tip = tip_rows > 0 && !tip_above;
    let inline_height = tip_rows.min(row_area.height.saturating_sub(1));
    // Beside a rail or inline tip, a one-row notice sits on the row above it instead of squeezing it.
    let above_rail =
        block == 0 && row_area.height > 1 && (!crate::rail::items(app).is_empty() || inline_tip);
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
        let y = if inline_tip {
            row_area
                .bottom()
                .saturating_sub(inline_height + 1)
                .max(row_area.y)
        } else {
            row_area.bottom() - 2
        };
        let row = Rect {
            x: row_area.right() - width,
            y,
            width,
            height: 1,
        };
        notice::draw(app, f, row, false);
    } else {
        notice::draw(app, f, loading_chunks[3], false);
    }
    if tip_above && area.height > 1 {
        let tip_rect = Rect {
            x: area.x,
            y: tip_top_y,
            width: tip_w,
            height: tip_rows.min(area.height - 1),
        };
        user_hint::draw(app, f, tip_rect, tip_lines);
    } else if inline_tip && inline_height > 0 {
        let row = Rect {
            y: row_area.bottom() - inline_height,
            height: inline_height,
            ..row_area
        };
        user_hint::draw(app, f, row, tip_lines);
    }
}

/// Available columns for a tip: leaves room when a one-row notice shares the top row beside a rail.
fn tip_width(app: &App, width: u16) -> u16 {
    if row1_occupied(app) && !crate::rail::items(app).is_empty() && notice_block(app, width) == 0 {
        let notice_w = notice::width(app);
        if notice_w > 0 {
            return width.saturating_sub(notice_w.min(width) + 2);
        }
    }
    width
}

/// Whether row 1 of the loading area already holds a spinner, rail chips, or queue hints.
fn row1_occupied(app: &App) -> bool {
    matches!(
        app.session.status,
        Status::Starting | Status::Generating { .. }
    ) || app.view.command_loading
        || !crate::rail::items(app).is_empty()
        || (crate::input::composer_reachable(app)
            && crate::message_queue::mode_hints(app).is_some())
}

/// Rows of the wrapped-failure block under the loading row: 0 when the notice fits beside the narrator and feedback.
fn notice_block(app: &App, width: u16) -> u16 {
    let feedback = feedback_bar::width(app);
    let others = narrator::width(app) + feedback + u16::from(feedback > 0);
    notice::block_rows(app, width.saturating_sub(others), width)
}

/// Loading-area height: a 1-row tip reuses the reserved row; only a 2-row wrapped tip adds 1 row.
pub(crate) fn loading_height(app: &App, width: u16, screen_height: u16) -> u16 {
    let base = if app.view.transcript.is_empty() { 3 } else { 2 };
    let line = loading_line_width(app, width);
    let rows = loading::failure::rows(app, width).max(loading::rows(app, line));
    let tip_rows = user_hint::rows(app, tip_width(app, width), screen_height);
    if tip_rows == 0 {
        return base.max(rows.saturating_add(1)) + notice_block(app, width);
    }
    if row1_occupied(app) {
        base.max(rows.saturating_add(1)) + notice_block(app, width) + tip_rows.saturating_sub(1)
    } else {
        base.max(rows.max(tip_rows).saturating_add(1)) + notice_block(app, width)
    }
}

/// The loading line's share of the row once the narrator, rail, notice and feedback take theirs.
fn loading_line_width(app: &App, width: u16) -> u16 {
    let above_rail = !crate::rail::items(app).is_empty();
    let notice = match notice_block(app, width) == 0 && !above_rail {
        true => notice::width(app),
        false => 0,
    };
    let feedback = feedback_bar::width(app);
    let others = narrator::width(app) + notice + feedback + u16::from(feedback > 0);
    width.saturating_sub(others + rail::width_beside(app, width, others))
}
